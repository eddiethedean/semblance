"""Ontology-read HTTP handlers for Foundry API v2."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import replace
from functools import cache
from typing import Any, TypeVar, cast

from fastapi import APIRouter, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse

from semblance.security import SecurityContext, SecurityError, SecurityRuntime
from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    project_resource,
    reject_resource,
    resource_visible,
    security_context,
    security_page,
)
from semblance_foundry.config import FoundryProject
from semblance_foundry.errors import FoundryError
from semblance_foundry.ids import PageTokenCodec
from semblance_foundry.models import (
    ActionTypeV2,
    ExecuteQueryRequest,
    ListActionTypesResponse,
    ListObjectsResponse,
    ListObjectTypesResponse,
    ListOntologiesResponse,
    ListQueryTypesResponse,
    ObjectTypeV2,
    OntologyV2,
    PropertyTypeV2,
    QueryTypeV2,
    SearchObjectsRequest,
)
from semblance_foundry.pagination import paginate
from semblance_foundry.state import (
    ActionTypeRecord,
    FoundryState,
    ObjectRecord,
    ObjectTypeRecord,
    OntologyRecord,
    PropertyTypeRecord,
    QueryTypeRecord,
)

_OBJECT_TYPE_PATH = "/api/v2/ontologies/{ontology}/objectTypes/{objectType}"
_LINK_TYPE_PATH = f"{_OBJECT_TYPE_PATH}/outgoingLinkTypes/{{linkType}}"
_OBJECT_PATH = "/api/v2/ontologies/{ontology}/objects/{objectType}"
_LINK_PATH = f"{_OBJECT_PATH}/{{primaryKey}}/links/{{linkType}}"
_RecordT = TypeVar("_RecordT")


def _mock(request: Request) -> Any:
    return request.app.state.foundry_mock


def _state(request: Request) -> FoundryState:
    return cast(FoundryState, _mock(request).state)


def _codec(request: Request) -> PageTokenCodec:
    return cast(PageTokenCodec, _mock(request).page_token_codec)


def _page_defaults(request: Request) -> tuple[int, int]:
    cfg = _mock(request).config
    return cfg.default_page_size, cfg.max_page_size


def _project(request: Request, ontology: OntologyRecord) -> FoundryProject | None:
    projects: tuple[FoundryProject, ...] = _mock(request).config.security_projects
    return next(
        (project for project in projects if ontology.api_name in project.ontologies),
        None,
    )


def _project_visible(request: Request, ontology: OntologyRecord) -> bool:
    project = _project(request, ontology)
    context = security_context(request)
    return project is None or (
        context is not None and bool(project.view_roles & context.principal.roles)
    )


def _require_lookup(
    request: Request,
    record: _RecordT | None,
    error_name: str,
    parameters: dict[str, Any],
    *,
    authorize: Callable[[Request, _RecordT], None] = authorize_resource,
) -> _RecordT:
    if record is not None:
        try:
            authorize(request, record)
        except SecurityError as exc:
            # The security runtime has already recorded the reason for denial.
            if exc.status_code != 404 or exc.reason not in {
                "project_visibility",
                "resource_denied",
            }:
                raise
        else:
            return record
    raise FoundryError(404, "NOT_FOUND", error_name, parameters)


def _require_ontology(
    request: Request, ontology: str, *, check_resource: bool = False
) -> OntologyRecord:
    def authorize(request: Request, record: OntologyRecord) -> None:
        if not _project_visible(request, record):
            reject_resource(request, 404, "project_visibility")
        if check_resource:
            authorize_resource(request, record)

    return _require_lookup(
        request,
        _state(request).resolve_ontology(ontology),
        "OntologyNotFound",
        {"ontology": ontology},
        authorize=authorize,
    )


def _authorize_type(request: Request, operation: str, record: object) -> None:
    context = security_context(request)
    runtime = cast(SecurityRuntime | None, _mock(request).security)
    if context is None or runtime is None:
        return
    reader = runtime.read_context(context, operation)
    if reader is None:
        policy = runtime.profile.policy_for(operation)
        status = 404 if policy is not None and policy.conceal else 403
        runtime.reject(context, status, "resource_denied")
    runtime.authorize(reader, resource=record)


def _type_visible(request: Request, operation: str, record: object) -> bool:
    context = security_context(request)
    runtime = cast(SecurityRuntime | None, _mock(request).security)
    if context is None or runtime is None:
        return True
    reader = runtime.read_context(context, operation)
    return reader is not None and runtime.visible(reader, resource=record)


def _require_object_type(
    request: Request, ontology: str, ontology_name: str, object_type: str
) -> ObjectTypeRecord:
    return _require_lookup(
        request,
        _state(request).get_object_type(ontology_name, object_type),
        "ObjectTypeNotFound",
        {"ontology": ontology, "objectType": object_type},
        authorize=lambda req, record: _authorize_type(
            req, f"GET {_OBJECT_TYPE_PATH}", record
        ),
    )


def _ontology_v2(rec: OntologyRecord) -> OntologyV2:
    return OntologyV2(
        apiName=rec.api_name,
        displayName=rec.display_name,
        description=rec.description,
        rid=rec.rid,
    )


def _object_type_v2(rec: ObjectTypeRecord) -> ObjectTypeV2:
    props = {
        name: PropertyTypeV2(
            description=p.description,
            displayName=p.display_name,
            dataType=p.data_type,
            rid=p.rid,
        )
        for name, p in rec.properties.items()
    }
    return ObjectTypeV2(
        apiName=rec.api_name,
        displayName=rec.display_name,
        description=rec.description,
        status=rec.status,
        primaryKey=rec.primary_key,
        properties=props,
        rid=rec.rid,
    )


def _project_object_type(
    runtime: SecurityRuntime, reader: SecurityContext, record: ObjectTypeRecord
) -> dict[str, Any]:
    payload = jsonable_encoder(_object_type_v2(record))
    return cast(dict[str, Any], jsonable_encoder(runtime.project(reader, payload)))


def _projected_type_record(payload: dict[str, Any]) -> ObjectTypeRecord:
    def value(
        model: type[ObjectTypeV2] | type[PropertyTypeV2],
        data: dict[str, Any],
        field_name: str,
        default: Any = None,
    ) -> Any:
        key = model.model_fields[field_name].alias or field_name
        return data.get(key, data.get(field_name, default))

    properties: dict[str, PropertyTypeRecord] = {}
    projected_properties = payload.get("properties")
    if isinstance(projected_properties, dict):
        for name, prop in projected_properties.items():
            if isinstance(prop, dict):
                properties[name] = PropertyTypeRecord(
                    api_name=name,
                    data_type=value(PropertyTypeV2, prop, "data_type", {}),
                    display_name=value(PropertyTypeV2, prop, "display_name"),
                    description=value(PropertyTypeV2, prop, "description"),
                    rid=value(PropertyTypeV2, prop, "rid", ""),
                )
    return ObjectTypeRecord(
        api_name=value(ObjectTypeV2, payload, "api_name", ""),
        ontology=payload.get("ontology", ""),
        primary_key=value(ObjectTypeV2, payload, "primary_key", ""),
        display_name=value(ObjectTypeV2, payload, "display_name"),
        description=value(ObjectTypeV2, payload, "description"),
        status=value(ObjectTypeV2, payload, "status", ""),
        rid=value(ObjectTypeV2, payload, "rid", ""),
        properties=properties,
    )


def _object_resource(rec: ObjectRecord) -> dict[str, Any]:
    return {
        **rec.properties,
        "ontology": rec.ontology,
        "object_type": rec.object_type,
        "primary_key": rec.primary_key,
        "resource_kind": "object",
    }


def _require_object(
    request: Request,
    state: FoundryState,
    ontology: str,
    object_type: str,
    primary_key: str,
) -> ObjectRecord:
    return _require_lookup(
        request,
        state.get_object(ontology, object_type, primary_key),
        "ObjectNotFound",
        {"objectType": object_type, "primaryKey": primary_key},
        authorize=lambda req, record: authorize_resource(req, _object_resource(record)),
    )


def _intersect_properties(value: Any, allowed: Any) -> Any:
    if isinstance(value, dict) and isinstance(allowed, dict):
        return {
            key: _intersect_properties(item, allowed[key])
            for key, item in value.items()
            if key in allowed
        }
    if isinstance(value, list) and isinstance(allowed, list):
        if len(value) == len(allowed):
            return [
                _intersect_properties(item, permitted)
                for item, permitted in zip(value, allowed, strict=True)
            ]
    elif type(value) is type(allowed) and value == allowed:
        return value
    return None


def _scoped_query_state(
    request: Request, state: FoundryState, ontology: str
) -> FoundryState:
    context = security_context(request)
    runtime = cast(SecurityRuntime | None, _mock(request).security)
    if context is None or runtime is None:
        return state
    readers = (
        runtime.read_context(context, f"GET {_OBJECT_PATH}"),
        runtime.read_context(context, f"GET {_OBJECT_PATH}/{{primaryKey}}"),
    )
    scoped = FoundryState(seed=state.seed)
    scoped.revision = state.revision
    scoped.ontologies[ontology] = deepcopy(state.ontologies[ontology])
    type_reader = runtime.read_context(context, f"GET {_OBJECT_TYPE_PATH}")
    if type_reader is not None:
        for key, object_type in state.object_types.items():
            if (
                key[0] != ontology
                or not runtime.visible(type_reader, resource=object_type)
                or not runtime.visible(context, resource=object_type)
            ):
                continue
            if (
                type_reader.policy is not None
                and type_reader.policy.response_projections
            ):
                payload = _project_object_type(runtime, type_reader, object_type)
                scoped.object_types[key] = _projected_type_record(payload)
            else:
                scoped.object_types[key] = deepcopy(object_type)
    for object_key, rec in state.objects.items():
        if object_key[:2] not in scoped.object_types:
            continue
        resource = _object_resource(rec)
        if not runtime.visible(context, resource=resource) or any(
            reader is None or not runtime.visible(reader, resource=resource)
            for reader in readers
        ):
            continue
        projected: dict[str, Any] | None = None
        try:
            for reader in readers:
                if (
                    reader is not None
                    and reader.policy
                    and reader.policy.response_projections
                ):
                    allowed = jsonable_encoder(runtime.project(reader, rec.properties))
                    projected = (
                        allowed
                        if projected is None
                        else _intersect_properties(projected, allowed)
                    )
        except SecurityError as exc:
            if exc.reason != "invalid_response_projection":
                raise
            # An ontology may contain types outside a configured projection.
            continue
        scoped.objects[object_key] = replace(
            rec, properties=deepcopy(rec.properties if projected is None else projected)
        )
    link_reader = runtime.read_context(context, f"GET {_LINK_PATH}")
    if link_reader is not None:

        @cache
        def link_endpoint_visible(key: tuple[str, str, str]) -> bool:
            return key in scoped.objects and runtime.visible(
                link_reader, resource=_object_resource(state.objects[key])
            )

        for key, link in state.link_types.items():
            if (
                key[0] != ontology
                or (ontology, link.from_object_type) not in scoped.object_types
                or (ontology, link.to_object_type) not in scoped.object_types
                or not _type_visible(request, f"GET {_LINK_TYPE_PATH}", link)
                or not runtime.visible(context, resource=link)
            ):
                continue
            pairs = [
                (src, dst)
                for src, dst in link.pairs
                if link_endpoint_visible((ontology, link.from_object_type, src))
                and link_endpoint_visible((ontology, link.to_object_type, dst))
            ]
            scoped.link_types[key] = replace(link, pairs=pairs)
    return scoped


def _object_payload(
    request: Request, rec: ObjectRecord, ot: ObjectTypeRecord, select: list[str] | None
) -> dict[str, Any]:
    properties = project_resource(request, rec.properties)
    keys = list(properties)
    if select:
        allowed = set(select) | {ot.primary_key}
        keys = [k for k in keys if k in allowed]
    payload: dict[str, Any] = {
        "__rid": rec.rid,
        "__primaryKey": rec.primary_key,
    }
    for key in keys:
        payload[key] = properties[key]
    return payload


def _invalid_query(reason: str, **parameters: Any) -> FoundryError:
    return FoundryError(
        status_code=400,
        error_code="INVALID_ARGUMENT",
        error_name="InvalidQuery",
        parameters={**parameters, "reason": reason},
    )


def _where_conditions(where: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    typ = where.get("type")
    if typ == "eq":
        field = where.get("field")
        if not isinstance(field, str) or not field or "value" not in where:
            raise _invalid_query("eq must contain a field name and a value")
        yield field, where["value"]
        return
    if typ != "and":
        raise _invalid_query("only eq and and are supported", type=typ)
    clauses = where.get("value", where.get("items"))
    if isinstance(clauses, list) and not clauses:
        clauses = where.get("items", clauses)
    if not isinstance(clauses, list):
        raise _invalid_query("and.value must be a list")
    for clause in clauses:
        if not isinstance(clause, dict):
            raise _invalid_query("and.value must contain filter objects")
        yield from _where_conditions(clause)


def _match_where(
    obj: dict[str, Any], conditions: tuple[tuple[str, Any], ...], *, filtered: bool
) -> bool:
    return all(
        (not filtered or field in obj) and obj.get(field) == value
        for field, value in conditions
    )


def _action_v2(rec: ActionTypeRecord) -> ActionTypeV2:
    return ActionTypeV2(
        apiName=rec.api_name,
        displayName=rec.display_name,
        description=rec.description,
        parameters=rec.parameters,
        rid=rec.rid,
    )


def _query_v2(rec: QueryTypeRecord) -> QueryTypeV2:
    return QueryTypeV2(
        apiName=rec.api_name,
        displayName=rec.display_name,
        description=rec.description,
        rid=rec.rid,
    )


def _unsupported(request: Request, operation: str) -> None:
    if _mock(request).config.auth == "strict":
        raise FoundryError(
            status_code=501,
            error_code="UNKNOWN",
            error_name="UnsupportedOperation",
            parameters={"operation": operation},
        )
    raise FoundryError(
        status_code=404,
        error_code="NOT_FOUND",
        error_name="NotFound",
        parameters={"operation": operation},
    )


def create_ontology_router() -> APIRouter:
    router = APIRouter(route_class=SecurityRoute)

    @router.get("/api/v2/ontologies", response_model=ListOntologiesResponse)
    def list_ontologies(request: Request) -> ListOntologiesResponse:
        state = _state(request)
        data = [
            _ontology_v2(o)
            for o in state.list_ontologies()
            if _project_visible(request, o) and resource_visible(request, o)
        ]
        return ListOntologiesResponse(data=data)

    @router.get(
        "/api/v2/ontologies/{ontology}",
        response_model=OntologyV2,
    )
    def get_ontology(request: Request, ontology: str) -> OntologyV2:
        rec = _require_ontology(request, ontology, check_resource=True)
        return _ontology_v2(rec)

    @router.get(
        "/api/v2/ontologies/{ontology}/objectTypes",
        response_model=ListObjectTypesResponse,
        response_model_exclude_none=True,
    )
    def list_object_types(
        request: Request,
        ontology: str,
        page_size: int | None = Query(default=None, alias="pageSize"),
        page_token: str | None = Query(default=None, alias="pageToken"),
    ) -> ListObjectTypesResponse | JSONResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        items = [
            item
            for item in state.list_object_types(ont.api_name)
            if _type_visible(request, f"GET {_OBJECT_TYPE_PATH}", item)
            and resource_visible(request, item)
        ]
        default_ps, max_ps = _page_defaults(request)
        page, token = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(request, f"objectTypes:{ont.api_name}"),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        result = ListObjectTypesResponse(
            data=[_object_type_v2(rec) for rec in page],
            nextPageToken=token,
        )
        context = security_context(request)
        runtime = cast(SecurityRuntime | None, _mock(request).security)
        if context is not None and runtime is not None:
            reader = runtime.read_context(context, f"GET {_OBJECT_TYPE_PATH}")
            if (
                reader is not None
                and reader.policy
                and reader.policy.response_projections
            ):
                payload: dict[str, Any] = {
                    "data": [
                        _project_object_type(runtime, reader, rec) for rec in page
                    ],
                }
                if token is not None:
                    payload["nextPageToken"] = token
                if context.policy is not None and context.policy.response_projections:
                    list_projection = runtime.project(
                        context,
                        jsonable_encoder(result, exclude_none=True),
                        items_field=None
                        if context.policy.project_whole_response
                        else "data",
                    )
                    payload = _intersect_properties(
                        jsonable_encoder(list_projection), payload
                    )
                request.state.security_resource_projected = True
                return JSONResponse(
                    payload, headers={"cache-control": "private, no-store"}
                )
        return result

    @router.get(
        _OBJECT_TYPE_PATH,
        response_model=ObjectTypeV2,
    )
    def get_object_type(
        request: Request, ontology: str, objectType: str
    ) -> ObjectTypeV2:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        rec = _require_lookup(
            request,
            state.get_object_type(ont.api_name, objectType),
            "ObjectTypeNotFound",
            {"ontology": ontology, "objectType": objectType},
        )
        return _object_type_v2(rec)

    @router.get(
        _OBJECT_PATH,
        response_model=ListObjectsResponse,
        response_model_exclude_none=True,
    )
    def list_objects(
        request: Request,
        ontology: str,
        objectType: str,
        page_size: int | None = Query(default=None, alias="pageSize"),
        page_token: str | None = Query(default=None, alias="pageToken"),
        select: list[str] | None = Query(default=None),
    ) -> ListObjectsResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        ot = _require_object_type(request, ontology, ont.api_name, objectType)
        items = [
            item
            for item in state.list_objects(ont.api_name, objectType)
            if resource_visible(request, _object_resource(item))
        ]
        default_ps, max_ps = _page_defaults(request)
        page, token = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(request, f"objects:{ont.api_name}:{objectType}"),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        return ListObjectsResponse(
            data=[_object_payload(request, o, ot, select) for o in page],
            nextPageToken=token,
        )

    @router.post(
        "/api/v2/ontologies/{ontology}/objects/{objectType}/search",
        response_model=ListObjectsResponse,
        response_model_exclude_none=True,
    )
    def search_objects(
        request: Request,
        ontology: str,
        objectType: str,
        body: SearchObjectsRequest,
    ) -> ListObjectsResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        ot = _require_object_type(request, ontology, ont.api_name, objectType)
        context = security_context(request)
        filtered = context is not None and context.policy is not None
        conditions = tuple(_where_conditions(body.where)) if body.where else ()
        items = [
            o
            for o in state.list_objects(ont.api_name, objectType)
            if resource_visible(request, _object_resource(o))
            and _match_where(
                project_resource(request, o.properties, mark=False),
                conditions,
                filtered=filtered,
            )
        ]
        default_ps, max_ps = _page_defaults(request)
        where_blob = json.dumps(
            {"where": body.where, "select": body.select},
            sort_keys=True,
            default=str,
        )
        where_digest = hashlib.sha256(where_blob.encode()).hexdigest()[:16]
        page, token = paginate(
            items,
            page_size=body.page_size,
            page_token=body.page_token,
            resource=security_page(
                request, f"search:{ont.api_name}:{objectType}:{where_digest}"
            ),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        return ListObjectsResponse(
            data=[_object_payload(request, o, ot, body.select) for o in page],
            nextPageToken=token,
        )

    @router.get(
        _LINK_PATH,
        response_model=ListObjectsResponse,
        response_model_exclude_none=True,
    )
    def list_linked_objects(
        request: Request,
        ontology: str,
        objectType: str,
        primaryKey: str,
        linkType: str,
        page_size: int | None = Query(default=None, alias="pageSize"),
        page_token: str | None = Query(default=None, alias="pageToken"),
        select: list[str] | None = Query(default=None),
    ) -> ListObjectsResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        _require_object_type(request, ontology, ont.api_name, objectType)
        _require_object(request, state, ont.api_name, objectType, primaryKey)
        link = state.get_link_type(ont.api_name, linkType)
        if (
            link is not None
            and link.from_object_type != objectType
            and security_context(request) is not None
        ):
            link = None
        lt = _require_lookup(
            request,
            link,
            "LinkTypeNotFound",
            {"linkType": linkType},
            authorize=lambda req, record: _authorize_type(
                req, f"GET {_LINK_TYPE_PATH}", record
            ),
        )
        to_ot = _require_lookup(
            request,
            state.get_object_type(ont.api_name, lt.to_object_type),
            "LinkTypeNotFound",
            {"linkType": linkType},
            authorize=lambda req, record: _authorize_type(
                req, f"GET {_OBJECT_TYPE_PATH}", record
            ),
        )
        items = [
            item
            for item in state.linked_objects(
                ont.api_name, objectType, primaryKey, linkType
            )
            if resource_visible(request, _object_resource(item))
        ]
        default_ps, max_ps = _page_defaults(request)
        page, token = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(
                request, f"links:{ont.api_name}:{objectType}:{primaryKey}:{linkType}"
            ),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        return ListObjectsResponse(
            data=[_object_payload(request, o, to_ot, select) for o in page],
            nextPageToken=token,
        )

    @router.get(
        f"{_OBJECT_PATH}/{{primaryKey}}",
        response_model=None,
    )
    def get_object(
        request: Request,
        ontology: str,
        objectType: str,
        primaryKey: str,
        select: list[str] | None = Query(default=None),
    ) -> dict[str, Any]:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        ot = _require_object_type(request, ontology, ont.api_name, objectType)
        rec = _require_object(request, state, ont.api_name, objectType, primaryKey)
        return _object_payload(request, rec, ot, select)

    @router.get(
        "/api/v2/ontologies/{ontology}/actionTypes",
        response_model=ListActionTypesResponse,
        response_model_exclude_none=True,
    )
    def list_action_types(
        request: Request,
        ontology: str,
        page_size: int | None = Query(default=None, alias="pageSize"),
        page_token: str | None = Query(default=None, alias="pageToken"),
    ) -> ListActionTypesResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        items = [
            item
            for item in state.list_action_types(ont.api_name)
            if resource_visible(request, item)
        ]
        default_ps, max_ps = _page_defaults(request)
        page, token = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(request, f"actionTypes:{ont.api_name}"),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        return ListActionTypesResponse(
            data=[_action_v2(i) for i in page],
            nextPageToken=token,
        )

    @router.get(
        "/api/v2/ontologies/{ontology}/actionTypes/{actionType}",
        response_model=ActionTypeV2,
    )
    def get_action_type(
        request: Request, ontology: str, actionType: str
    ) -> ActionTypeV2:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        rec = _require_lookup(
            request,
            state.get_action_type(ont.api_name, actionType),
            "ActionTypeNotFound",
            {"actionType": actionType},
        )
        return _action_v2(rec)

    @router.get(
        "/api/v2/ontologies/{ontology}/queryTypes",
        response_model=ListQueryTypesResponse,
        response_model_exclude_none=True,
    )
    def list_query_types(
        request: Request,
        ontology: str,
        page_size: int | None = Query(default=None, alias="pageSize"),
        page_token: str | None = Query(default=None, alias="pageToken"),
    ) -> ListQueryTypesResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        items = [
            item
            for item in state.list_query_types(ont.api_name)
            if resource_visible(request, item)
        ]
        default_ps, max_ps = _page_defaults(request)
        page, token = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(request, f"queryTypes:{ont.api_name}"),
            codec=_codec(request),
            revision=state.revision,
            default_page_size=default_ps,
            max_page_size=max_ps,
        )
        return ListQueryTypesResponse(
            data=[_query_v2(i) for i in page],
            nextPageToken=token,
        )

    @router.get(
        "/api/v2/ontologies/{ontology}/queryTypes/{queryApiName}",
        response_model=QueryTypeV2,
    )
    def get_query_type(
        request: Request, ontology: str, queryApiName: str
    ) -> QueryTypeV2:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        rec = _require_lookup(
            request,
            state.get_query_type(ont.api_name, queryApiName),
            "QueryTypeNotFound",
            {"queryApiName": queryApiName},
        )
        return _query_v2(rec)

    @router.post(
        "/api/v2/ontologies/{ontology}/queries/{queryApiName}/execute",
    )
    def execute_query(
        request: Request,
        response: Response,
        ontology: str,
        queryApiName: str,
        body: ExecuteQueryRequest,
    ) -> Any:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        rec = _require_lookup(
            request,
            state.get_query_type(ont.api_name, queryApiName),
            "QueryTypeNotFound",
            {"queryApiName": queryApiName},
        )
        project = _project(request, ont)
        context = security_context(request)
        if (
            project is not None
            and project.query_roles is not None
            and (context is None or not (project.query_roles & context.principal.roles))
        ):
            reject_resource(request, 403, "project_query_grant")
        callback = state.query_callbacks.get(queryApiName)
        result = (
            callback(body.parameters, _scoped_query_state(request, state, ont.api_name))
            if callback is not None
            else rec.static_result
        )
        if result is None and callback is None:
            result = {"value": None}
        if context and context.policy and context.policy.response_projections:
            if isinstance(result, Response):
                request.state.security_project_whole_response = True
            else:
                runtime = cast(SecurityRuntime, _mock(request).security)
                result = runtime.project(context, result)
                request.state.security_resource_projected = True
                response.headers["cache-control"] = "private, no-store"
        return result

    @router.post(
        "/api/v2/ontologies/{ontology}/actions/{actionType}/apply",
    )
    def apply_action(request: Request, ontology: str, actionType: str) -> None:
        _require_ontology(request, ontology)
        _unsupported(request, "ApplyAction")

    @router.post(
        "/api/v2/ontologies/{ontology}/actions/{actionType}/applyBatch",
    )
    def apply_action_batch(request: Request, ontology: str, actionType: str) -> None:
        _require_ontology(request, ontology)
        _unsupported(request, "ApplyActionBatch")

    return router

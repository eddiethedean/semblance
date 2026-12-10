"""Ontology-read HTTP handlers for Foundry API v2."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from functools import cache
from typing import Any, cast

from fastapi import APIRouter, Query, Request, Response
from fastapi.encoders import jsonable_encoder

from semblance.security import SecurityError, SecurityRuntime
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
    QueryTypeRecord,
)

_OBJECT_PATH = "/api/v2/ontologies/{ontology}/objects/{objectType}"
_LINK_PATH = f"{_OBJECT_PATH}/{{primaryKey}}/links/{{linkType}}"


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


def _require_ontology(request: Request, ontology: str) -> OntologyRecord:
    rec = _state(request).resolve_ontology(ontology)
    if rec is None:
        raise FoundryError(
            status_code=404,
            error_code="NOT_FOUND",
            error_name="OntologyNotFound",
            parameters={"ontology": ontology},
        )
    if not _project_visible(request, rec):
        reject_resource(request, 404, "project_visibility")
    return rec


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


def _object_resource(rec: ObjectRecord) -> dict[str, Any]:
    return {
        **rec.properties,
        "ontology": rec.ontology,
        "object_type": rec.object_type,
        "primary_key": rec.primary_key,
        "resource_kind": "object",
    }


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
    for object_key, rec in state.objects.items():
        if object_key[0] != ontology:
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
    scoped.object_types = {
        key: deepcopy(rec)
        for key, rec in state.object_types.items()
        if key[0] == ontology and resource_visible(request, rec)
    }
    link_reader = runtime.read_context(context, f"GET {_LINK_PATH}")
    if link_reader is not None:

        @cache
        def link_endpoint_visible(key: tuple[str, str, str]) -> bool:
            return key in scoped.objects and runtime.visible(
                link_reader, resource=_object_resource(state.objects[key])
            )

        for key, link in state.link_types.items():
            if key[0] != ontology or not resource_visible(request, link):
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


def _match_where(
    obj: dict[str, Any], where: dict[str, Any] | None, *, filtered: bool = False
) -> bool:
    if not where:
        return True
    typ = where.get("type")
    if typ == "eq":
        field = where.get("field")
        return (not filtered or str(field) in obj) and obj.get(str(field)) == where.get(
            "value"
        )
    if typ == "and":
        clauses = where.get("value") or where.get("items") or []
        if not isinstance(clauses, list):
            raise FoundryError(
                status_code=400,
                error_code="INVALID_ARGUMENT",
                error_name="InvalidQuery",
                parameters={"reason": "and.value must be a list"},
            )
        if any(not isinstance(clause, dict) for clause in clauses):
            raise FoundryError(
                status_code=400,
                error_code="INVALID_ARGUMENT",
                error_name="InvalidQuery",
                parameters={"reason": "and.value must contain filter objects"},
            )
        return all(_match_where(obj, clause, filtered=filtered) for clause in clauses)
    raise FoundryError(
        status_code=400,
        error_code="INVALID_ARGUMENT",
        error_name="InvalidQuery",
        parameters={"type": typ, "reason": "only eq and and are supported"},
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
        rec = _require_ontology(request, ontology)
        authorize_resource(request, rec)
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
    ) -> ListObjectTypesResponse:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        items = [
            item
            for item in state.list_object_types(ont.api_name)
            if resource_visible(request, item)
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
        return ListObjectTypesResponse(
            data=[_object_type_v2(i) for i in page],
            nextPageToken=token,
        )

    @router.get(
        "/api/v2/ontologies/{ontology}/objectTypes/{objectType}",
        response_model=ObjectTypeV2,
    )
    def get_object_type(
        request: Request, ontology: str, objectType: str
    ) -> ObjectTypeV2:
        state = _state(request)
        ont = _require_ontology(request, ontology)
        rec = state.get_object_type(ont.api_name, objectType)
        if rec is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectTypeNotFound",
                parameters={"ontology": ontology, "objectType": objectType},
            )
        authorize_resource(request, rec)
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
        ot = state.get_object_type(ont.api_name, objectType)
        if ot is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectTypeNotFound",
                parameters={"ontology": ontology, "objectType": objectType},
            )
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
        ot = state.get_object_type(ont.api_name, objectType)
        if ot is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectTypeNotFound",
                parameters={"ontology": ontology, "objectType": objectType},
            )
        context = security_context(request)
        filtered = context is not None and context.policy is not None
        items = [
            o
            for o in state.list_objects(ont.api_name, objectType)
            if resource_visible(request, _object_resource(o))
            and _match_where(
                project_resource(request, o.properties, mark=False),
                body.where,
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
        source = state.get_object(ont.api_name, objectType, primaryKey)
        if source is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectNotFound",
                parameters={
                    "objectType": objectType,
                    "primaryKey": primaryKey,
                },
            )
        authorize_resource(request, _object_resource(source))
        lt = state.get_link_type(ont.api_name, linkType)
        if lt is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="LinkTypeNotFound",
                parameters={"linkType": linkType},
            )
        to_ot = state.get_object_type(ont.api_name, lt.to_object_type)
        if to_ot is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectTypeNotFound",
                parameters={"objectType": lt.to_object_type},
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
        ot = state.get_object_type(ont.api_name, objectType)
        if ot is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectTypeNotFound",
                parameters={"ontology": ontology, "objectType": objectType},
            )
        rec = state.get_object(ont.api_name, objectType, primaryKey)
        if rec is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ObjectNotFound",
                parameters={
                    "objectType": objectType,
                    "primaryKey": primaryKey,
                },
            )
        authorize_resource(request, _object_resource(rec))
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
        rec = state.get_action_type(ont.api_name, actionType)
        if rec is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="ActionTypeNotFound",
                parameters={"actionType": actionType},
            )
        authorize_resource(request, rec)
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
        rec = state.get_query_type(ont.api_name, queryApiName)
        if rec is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="QueryTypeNotFound",
                parameters={"queryApiName": queryApiName},
            )
        authorize_resource(request, rec)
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
        rec = state.get_query_type(ont.api_name, queryApiName)
        if rec is None:
            raise FoundryError(
                status_code=404,
                error_code="NOT_FOUND",
                error_name="QueryTypeNotFound",
                parameters={"queryApiName": queryApiName},
            )
        authorize_resource(request, rec)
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

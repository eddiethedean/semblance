"""Resolve the relationship between collections and generated item routes."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.routing import compile_path

from semblance._endpoint import EndpointSpec
from semblance._path_input import merge_path_input
from semblance._route_signature import model_type
from semblance._routing import (
    legacy_collection_path,
    legacy_path_params,
    matching_get_route,
    stateful_item_path,
)
from semblance.state import _ids_match

ItemIdentity = tuple[str, str, object]


@dataclass(frozen=True)
class ItemLookup:
    field: str
    reader: EndpointSpec | None = None


def collection_identities(
    specs: Sequence[EndpointSpec], *, stateful: bool
) -> dict[str, ItemLookup]:
    if not stateful:
        return {}
    items: dict[str, list[tuple[str, EndpointSpec]]] = {}
    for spec in specs:
        item = stateful_item_path(spec.path)
        if item is not None:
            collection, field = item
            items.setdefault(collection, []).append((field, spec))
    result = {}
    for spec in specs:
        if spec.methods != ["POST"] or spec._legacy_models or spec.path not in items:
            continue
        matching = items[spec.path]
        fields = {field for field, _ in matching}
        routes = tuple(f"{item.methods[0]} {item.path}" for _, item in matching)
        if len(fields) != 1:
            raise ValueError(
                f"POST {spec.path}: conflicting item ID fields on {', '.join(routes)}"
            )
        field = fields.pop()
        model = model_type(spec.output_annotation)
        if model is None or field not in model.model_fields:
            raise ValueError(
                f"POST {spec.path}: the response model must declare {field!r} for {', '.join(routes)}"
            )
        reader = next((item for _, item in matching if item.methods == ["GET"]), None)
        result[spec.path] = ItemLookup(field, reader)
    return result


def item_identity(
    spec: EndpointSpec, merged: BaseModel, path_params: Mapping[str, Any]
) -> ItemIdentity | None:
    binding = spec._binding
    assert binding is not None
    if binding.inferred or not spec._legacy_models:
        item = stateful_item_path(spec.path)
    else:
        names = legacy_path_params(spec.path)
        item = (legacy_collection_path(spec.path), names[0]) if names else None
        if item is None and spec.methods[0] == "GET":
            item = stateful_item_path(spec.path)
    if item is None:
        return None
    collection, field = item
    value = getattr(merged, field) if binding.inferred else path_params.get(field)
    return (collection, field, value) if value is not None else None


def _verify_id(
    value: object,
    field: str,
    route: EndpointSpec | None,
    *,
    public_segment: str | None = None,
    matches_reader: Callable[[str], bool] | None = None,
) -> object:
    valid = value is not None and value != ""
    if valid and route is None:
        return value
    if valid and route is not None:
        try:
            return _verify_route_id(route, field, value, public_segment, matches_reader)
        except (AssertionError, TypeError, ValueError, OverflowError):
            pass
    kind = "Generated" if public_segment is None else "Serialized"
    raise HTTPException(422, f"{kind} ID does not match the item path for {field!r}")


def verify_collection_id(value: object, lookup: ItemLookup) -> None:
    _verify_id(value, lookup.field, lookup.reader)


def _verify_route_id(
    route: EndpointSpec,
    field: str,
    value: object,
    public_segment: str | None,
    matches_reader: Callable[[str], bool] | None,
) -> object:
    regex, path, convertors = compile_path(route.path)
    convertor = convertors[field]
    binding = route._binding
    assert binding is not None
    segment = convertor.to_string(value) if public_segment is None else public_segment
    if not segment or {".", ".."}.intersection(segment.split("/")):
        raise ValueError("ID is not a usable path segment")
    url = path.replace(f"{{{field}}}", segment)
    if regex.fullmatch(url) is None:
        raise ValueError("ID does not match the item route")
    if matches_reader is not None and not matches_reader(url):
        raise ValueError("The public URL does not reach the item reader")
    bound = convertor.convert(segment)
    if binding.inferred:
        info = next(p.field_info for p in binding.graph.path_params if p.name == field)
        adapter: TypeAdapter[Any] = TypeAdapter(info.rebuild_annotation())
        bound = adapter.validate_python(bound)
    elif route.methods == ["GET"] and field in route.input_model.model_fields:
        # Explicit GETs validate the URL through the model, then look up the
        # original converter value. Required query inputs belong to the GET.
        try:
            merge_path_input(route.input_model, None, {field: bound})
        except ValidationError as exc:
            # Pydantic also reports dependent factories skipped after a
            # missing query field. The GET will validate those fields together.
            errors = exc.errors()
            if any(
                error["type"] not in {"missing", "default_factory_not_called"}
                or error["loc"] == (field,)
                for error in errors
            ) or not any(error["type"] == "missing" for error in errors):
                raise
    if not _ids_match(value, bound):
        raise ValueError("ID does not match the store lookup value")
    return bound


def _public_id_segments(
    field: str, record: BaseModel, exposed: Any, payload: Any
) -> Iterator[str]:
    if not isinstance(exposed, BaseModel) or not isinstance(payload, dict):
        return
    for name, model_field in type(exposed).model_fields.items():
        # A projection can copy the source ID into a differently named field.
        if name != field and (
            model_field.validation_alias != field or hasattr(record, name)
        ):
            continue
        key = model_field.serialization_alias
        if key is None:
            key = name
        if key not in payload:
            key = name
            if key not in payload:
                continue
        public_id = payload[key]
        if isinstance(public_id, bool):
            yield str(public_id).lower()
        elif isinstance(public_id, (int, float, str)):
            yield str(public_id)
        else:
            yield ""


def check_public_item_id(
    request: Request,
    spec: EndpointSpec,
    reader: EndpointSpec | None,
    item: ItemIdentity,
    record: BaseModel,
    exposed: Any,
    payload: Any,
    *,
    read_conflict: Callable[[ItemIdentity], BaseModel | None],
) -> None:
    collection, field, _ = item
    matches_reader = (
        partial(_matches_reader, request, spec.path, reader)
        if reader is not None
        else None
    )
    segments: list[str | None] = list(
        _public_id_segments(field, record, exposed, payload)
    )
    if not segments and reader is not None:
        segments.append(None)
    for segment in segments:
        bound = _verify_id(
            getattr(record, field),
            field,
            reader or spec,
            public_segment=segment,
            matches_reader=matches_reader if segment is not None else None,
        )
        if reader is not None and read_conflict((collection, field, bound)) is not None:
            raise HTTPException(409, "A record with that ID already exists")


def _matches_reader(
    request: Request, writer_path: str, reader: EndpointSpec, url: str
) -> bool:
    matched = matching_get_route(request, writer_path, url)
    return (
        isinstance(matched, APIRoute)
        and getattr(matched.endpoint, "__semblance_spec__", None) is reader
        and reader.status_code != 204
    )


def check_public_collection_id(
    request: Request,
    writer_path: str,
    lookup: ItemLookup,
    record: BaseModel,
    exposed: Any,
    payload: Any,
    *,
    read: Callable[[ItemIdentity, bool], BaseModel | None],
) -> None:
    reader = lookup.reader
    if reader is None:
        return

    segments: list[str | None] = list(
        _public_id_segments(lookup.field, record, exposed, payload)
    )
    for segment in segments or [None]:
        bound = _verify_id(
            getattr(record, lookup.field),
            lookup.field,
            reader,
            public_segment=segment,
            matches_reader=(
                partial(_matches_reader, request, writer_path, reader)
                if segment is not None
                else None
            ),
        )
        item_path = stateful_item_path(reader.path)
        assert item_path is not None
        collection, field = item_path
        if read((collection, field, bound), False) is not None:
            raise HTTPException(409, "A record with that ID already exists")

"""Resolve the relationship between collections and generated item routes."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, TypeAdapter
from starlette.routing import compile_path

from semblance._endpoint import EndpointSpec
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


def verify_collection_id(
    value: object,
    lookup: ItemLookup,
    *,
    public_segment: str | None = None,
    matches_reader: Callable[[str], bool] | None = None,
) -> object:
    reader = lookup.reader
    valid = value is not None and value != ""
    bound = value
    if valid and reader is not None:
        regex, path, convertors = compile_path(reader.path)
        convertor = convertors[lookup.field]
        binding = reader._binding
        assert binding is not None
        try:
            segment = (
                convertor.to_string(value) if public_segment is None else public_segment
            )
            if public_segment is not None and (
                not segment or {".", ".."}.intersection(segment.split("/"))
            ):
                raise ValueError("Serialized ID is not a usable path segment")
            url = path.replace(f"{{{lookup.field}}}", segment)
            if regex.fullmatch(url) is None:
                raise ValueError("ID does not match the item route")
            if matches_reader is not None and not matches_reader(url):
                raise ValueError("The public URL does not reach the item reader")
            bound = convertor.convert(segment)
            info = (
                next(
                    field.field_info
                    for field in binding.graph.path_params
                    if field.name == lookup.field
                )
                if binding.inferred
                else reader.input_model.model_fields.get(lookup.field)
            )
            if info is not None:
                adapter: TypeAdapter[Any] = TypeAdapter(info.rebuild_annotation())
                validated = adapter.validate_python(bound)
                # Legacy handlers look up the converter value directly.
                if binding.inferred or public_segment is None:
                    bound = validated
            valid = _ids_match(value, bound)
        except (AssertionError, TypeError, ValueError, OverflowError):
            valid = False
    if not valid:
        kind = "Generated" if public_segment is None else "Serialized"
        raise HTTPException(
            422, f"{kind} ID does not match the item path for {lookup.field!r}"
        )
    return bound


def check_public_collection_id(
    request: Request,
    lookup: ItemLookup,
    record: BaseModel,
    exposed: Any,
    payload: Any,
    *,
    read: Callable[[ItemIdentity, bool], BaseModel | None],
) -> None:
    reader = lookup.reader
    if (
        reader is None
        or not isinstance(exposed, BaseModel)
        or not isinstance(payload, dict)
    ):
        return

    def matches_reader(url: str) -> bool:
        matched = matching_get_route(request, url)
        matched_spec: object = (
            getattr(matched.endpoint, "__semblance_spec__", None)
            if isinstance(matched, APIRoute)
            else None
        )
        return matched_spec is reader and reader.status_code != 204

    for name, model_field in type(exposed).model_fields.items():
        # A projection can copy the source ID into a differently named field.
        if name != lookup.field and (
            model_field.validation_alias != lookup.field or hasattr(record, name)
        ):
            continue
        key = (
            model_field.serialization_alias
            if model_field.serialization_alias is not None
            else name
        )
        if key not in payload:
            key = name
            if key not in payload:
                continue
        public_id = payload[key]
        if isinstance(public_id, bool):
            segment = str(public_id).lower()
        elif isinstance(public_id, (int, float, str)):
            segment = str(public_id)
        else:
            segment = ""
        bound = verify_collection_id(
            getattr(record, lookup.field),
            lookup,
            public_segment=segment,
            matches_reader=matches_reader,
        )
        item_path = stateful_item_path(reader.path)
        assert item_path is not None
        collection, field = item_path
        if read((collection, field, bound), False) is not None:
            raise HTTPException(409, "A record with that ID already exists")

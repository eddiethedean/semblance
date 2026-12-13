"""Resolve the relationship between collections and generated item routes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from semblance._endpoint import EndpointSpec
from semblance._route_signature import model_type
from semblance._routing import (
    legacy_collection_path,
    legacy_path_params,
    stateful_item_path,
)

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

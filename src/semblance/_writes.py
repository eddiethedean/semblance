"""Coordinate authorized state changes and render before committing them."""

from collections.abc import Callable
from typing import TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from semblance._collections import ItemIdentity, ItemLookup, _verify_id
from semblance._endpoint import EndpointSpec
from semblance.state import StatefulStore, _ids_match

_Rendered = TypeVar("_Rendered")


def write_record(
    store: StatefulStore,
    spec: EndpointSpec,
    item: ItemIdentity | None,
    lookup: ItemLookup | None,
    *,
    generate: Callable[[], BaseModel | list[BaseModel]],
    read: Callable[[ItemIdentity, bool], BaseModel | None],
    authorize: Callable[[BaseModel], None],
    authorize_replacement: Callable[[BaseModel, BaseModel], None],
    render: Callable[[BaseModel | list[BaseModel], bool, BaseModel | None], _Rendered],
) -> _Rendered:
    """Keep the read, authorization, rendering and mutation in one transaction."""
    method = spec.methods[0]
    with store.lock:
        current = read(item, True) if item and method == "PATCH" else None
        record = generate()
        if isinstance(record, list) or (item is None and method != "POST"):
            if item is not None and method != "POST":
                raise TypeError(f"{method} response must be a single model")
            if isinstance(record, BaseModel):
                authorize(record)
            return render(record, False, None)
        if item is not None:
            collection, field, value = item
            if field in type(record).model_fields or (
                method != "PATCH" and "id" in type(record).model_fields
            ):
                try:
                    record = store.with_id(record, field, value)
                except ValidationError as exc:
                    if spec._legacy_models:
                        raise
                    raise HTTPException(
                        422, "Generated record cannot bind the path ID"
                    ) from exc
            if not spec._legacy_models and not _ids_match(
                getattr(record, field, None), value
            ):
                raise HTTPException(
                    422, "Generated record has a different ID from the path"
                )
            if method == "PUT":
                current = read(item, False)
        else:
            collection, field, value = (
                spec.path,
                lookup.field if lookup else "id",
                None,
            )
        if current is None:
            record = store.prepare(record, field if item is None else "id")
        if lookup is not None:
            _verify_id(getattr(record, lookup.field, None), lookup.field, lookup.reader)
        if (
            method == "POST"
            and not spec._legacy_models
            and (item is not None or lookup is not None)
        ):
            identity = getattr(record, field, None)
            if read((collection, field, identity), False) is not None:
                raise HTTPException(409, "A record with that ID already exists")
        authorize(record)
        if current is not None and method in {"PUT", "PATCH"}:
            authorize_replacement(current, record)
        response = render(record, True, current)
        if current is None:
            store.append(collection, record)
        else:
            store.update(collection, value, record, field)
        return response


def delete_item(
    store: StatefulStore,
    item: ItemIdentity,
    read: Callable[[ItemIdentity, bool], BaseModel | None],
) -> None:
    with store.lock:
        read(item, True)
        collection, field, value = item
        store.remove(collection, value, field)

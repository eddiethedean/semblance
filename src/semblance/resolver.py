"""
Constraint resolution engine.

Inspects output models for dependency metadata (FromInput, DateRangeFrom,
WhenInput, ComputedFrom, or registered custom links), resolves against the
validated request input, and produces a dict of field overrides (values or
callables) for the Polyfactory layer.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from types import UnionType
from typing import Annotated, Any, Protocol, Union, get_args, get_origin

from fastapi import HTTPException
from pydantic import BaseModel
from starlette.requests import Request

from semblance.fixture_json import load_json_file, pick_where, resolve_pointer
from semblance.links import (
    ComputedFrom,
    DateRangeFrom,
    FromCookie,
    FromHeader,
    FromInput,
    FromJsonFixture,
    FromNestedFixture,
    WhenInput,
    get_field_metadata,
)
from semblance.plugins import is_registered


class _RandomLike(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


def _make_random_datetime_closure(
    start_dt: datetime, end_dt: datetime, rng: _RandomLike
) -> Callable[[], datetime]:
    def fn(
        s: datetime = start_dt,
        e: datetime = end_dt,
        r: _RandomLike = rng,
    ) -> datetime:
        delta = e - s
        if delta.total_seconds() <= 0:
            return s
        sec = r.uniform(0, delta.total_seconds())
        return s + timedelta(seconds=sec)

    return fn


def _get_nested_model(field_annotation: object) -> type[BaseModel] | None:
    """Extract BaseModel from field annotation (handles Optional[BaseModel])."""
    origin = get_origin(field_annotation)
    if origin is list:
        return None
    if origin is not None:
        args = getattr(field_annotation, "__args__", ())
        for arg in args:
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
        return None
    if isinstance(field_annotation, type) and issubclass(field_annotation, BaseModel):
        return field_annotation
    return None


def _annotation_variants(annotation: object) -> tuple[object, ...]:
    origin = get_origin(annotation)
    if origin is Annotated:
        return _annotation_variants(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return tuple(
            variant
            for arg in get_args(annotation)
            for variant in _annotation_variants(arg)
        )
    return (annotation,)


def _get_list_item_models(annotation: object) -> tuple[type[BaseModel], ...]:
    """Find all model variants inside a list, including nullable lists."""
    return tuple(
        dict.fromkeys(
            item
            for variant in _annotation_variants(annotation)
            if get_origin(variant) is list
            for arg in get_args(variant)
            for item in _annotation_variants(arg)
            if isinstance(item, type) and issubclass(item, BaseModel)
        )
    )


@dataclass(frozen=True)
class _NestedList:
    item_models: frozenset[type[BaseModel]]
    resolve: Callable[[type[BaseModel], int | None], dict[str, Any]]


def _has_output_links(
    model: type[BaseModel], ancestors: frozenset[type[BaseModel]]
) -> bool:
    if model in ancestors:
        return False
    ancestors = ancestors | {model}
    for name, field_info in model.model_fields.items():
        if get_field_metadata(model, name) is not None:
            return True
        annotation = field_info.annotation or object
        nested_models = _get_list_item_models(annotation)
        nested = _get_nested_model(annotation)
        if nested is not None:
            nested_models += (nested,)
        if any(_has_output_links(model, ancestors) for model in nested_models):
            return True
    return False


def resolve_overrides(
    output_model: type[BaseModel],
    input_model: type[BaseModel],
    input_instance: BaseModel,
    seed: int | None = None,
    request: Request | None = None,
    *,
    ancestors: frozenset[type[BaseModel]] = frozenset(),
) -> dict[str, Any]:
    """
    Build a dict of field overrides for the output model.

    Walks output_model fields, inspects Annotated metadata for links, and
    resolves each against input_instance (and optionally request for
    FromHeader/FromCookie). Returns mapping field_name -> value or callable() -> value.
    For nested BaseModel fields, value is {_nested: model, _overrides: dict}.
    When seed is set, uses a seeded RNG for determinism.
    """
    if output_model in ancestors:
        return {}
    ancestors = ancestors | {output_model}
    overrides: dict[str, Any] = {}
    input_data = input_instance.model_dump()
    rng = random.Random(seed) if seed is not None else random

    for name in output_model.model_fields:
        meta = get_field_metadata(output_model, name)
        if isinstance(meta, (FromJsonFixture, FromNestedFixture)):
            try:
                doc = load_json_file(meta.path)
                if isinstance(meta, FromJsonFixture):
                    pointer = meta.pointer
                    if meta.variant_from is not None:
                        variant_key = input_data.get(meta.variant_from)
                        if (
                            variant_key is not None
                            and str(variant_key) in meta.variants
                        ):
                            pointer = meta.variants[str(variant_key)]
                    overrides[name] = resolve_pointer(doc, pointer)
                else:
                    items = resolve_pointer(doc, meta.pointer)
                    if not isinstance(items, list):
                        raise KeyError("not a list")
                    if meta.where is not None:
                        overrides[name] = pick_where(
                            items, dict(meta.where), input_data
                        )
                    elif meta.index is not None:
                        overrides[name] = items[meta.index]
                    else:
                        if not items:
                            raise KeyError("empty")
                        overrides[name] = items[0]
            except (OSError, KeyError, IndexError, TypeError, ValueError) as exc:
                if meta.strict:
                    raise HTTPException(status_code=500, detail="Fixture miss") from exc
            continue

        if meta is None:
            annotation = output_model.model_fields[name].annotation or object
            item_models = frozenset(
                model
                for model in _get_list_item_models(annotation)
                if _has_output_links(model, ancestors)
            )
            if item_models:

                def resolve_items(
                    model: type[BaseModel], item_seed: int | None
                ) -> dict[str, Any]:
                    return resolve_overrides(
                        model,
                        input_model,
                        input_instance,
                        item_seed,
                        request,
                        ancestors=ancestors,
                    )

                overrides[name] = _NestedList(item_models, resolve_items)
                continue

        field_info = output_model.model_fields.get(name)
        if field_info is not None:
            nested_model = _get_nested_model(field_info.annotation or object)
            if nested_model is not None and nested_model not in ancestors:
                nested_overrides = resolve_overrides(
                    nested_model,
                    input_model,
                    input_instance,
                    seed=seed,
                    request=request,
                    ancestors=ancestors,
                )
                overrides[name] = {
                    "_nested": nested_model,
                    "_overrides": nested_overrides,
                }
                continue

        if meta is None:
            continue

        if isinstance(meta, FromHeader):
            if request is not None:
                val = request.headers.get(meta.name)
                if val is not None:
                    overrides[name] = val
        elif isinstance(meta, FromCookie):
            if request is not None:
                val = request.cookies.get(meta.name)
                if val is not None:
                    overrides[name] = val
        elif isinstance(meta, FromInput):
            val = input_data.get(meta.field)
            # When val is None (missing or optional input), no override is applied;
            # Polyfactory will generate a value for the field.
            if val is not None:
                overrides[name] = val

        elif isinstance(meta, WhenInput):
            if input_data.get(meta.condition_field) == meta.condition_value:
                inner = meta.then_link
                if isinstance(inner, FromInput):
                    val = input_data.get(inner.field)
                    if val is not None:
                        overrides[name] = val
                elif isinstance(inner, DateRangeFrom):
                    start_val = input_data.get(inner.start)
                    end_val = input_data.get(inner.end)
                    if start_val is not None and end_val is not None:
                        start = _to_datetime(start_val)
                        end = _to_datetime(
                            end_val, end_of_day=_end_of_day(start_val, end_val)
                        )
                        if start is not None and end is not None:
                            overrides[name] = _make_random_datetime_closure(
                                start, end, rng
                            )

        elif isinstance(meta, DateRangeFrom):
            start_val = input_data.get(meta.start)
            end_val = input_data.get(meta.end)
            if start_val is not None and end_val is not None:
                start = _to_datetime(start_val)
                end = _to_datetime(end_val, end_of_day=_end_of_day(start_val, end_val))
                if start is not None and end is not None:
                    overrides[name] = _make_random_datetime_closure(start, end, rng)

        elif isinstance(meta, ComputedFrom):
            overrides[name] = {"_computed": meta.fields, "_fn": meta.fn}

        elif is_registered(meta):
            val = meta.resolve(input_data, rng)
            if val is not None:
                overrides[name] = val

    return overrides


def _end_of_day(start_val: Any, end_val: Any) -> bool:
    start_is_date = isinstance(start_val, date) and not isinstance(start_val, datetime)
    end_is_date = isinstance(end_val, date) and not isinstance(end_val, datetime)
    return end_is_date and (not start_is_date or end_val > start_val)


def _to_datetime(value: Any, *, end_of_day: bool = False) -> datetime | None:
    """Convert a value to datetime (handles date, datetime, or ISO string)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date) and not isinstance(value, datetime):
        clock = time(23, 59, 59) if end_of_day else datetime.min.time()
        return datetime.combine(value, clock)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return None


def get_output_model_for_type(annotation: object) -> type[BaseModel] | None:
    """
    Resolve the concrete output model from an annotation like T or list[T].
    Returns the inner model for list[T], or the type itself for a single model.
    """
    origin = get_origin(annotation)
    if origin is list:
        args = getattr(annotation, "__args__", ())
        if args and isinstance(args[0], type):
            return args[0]
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None

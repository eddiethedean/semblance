"""
Dependency metadata and DSL for model-embedded constraints.

Declare how output fields relate to input using typing.Annotated and link
types (FromInput, DateRangeFrom, WhenInput, ComputedFrom). The resolver
builds Polyfactory overrides from these metadata; custom links are supported
via the plugin system (register_link).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FromInput:
    """Bind this output field to the value of a request input field by name.

    Use with typing.Annotated, e.g. Annotated[str, FromInput("name")].
    When the input field is None (missing or optional), no override is applied
    and Polyfactory generates a value for the field.
    """

    field: str


@dataclass(frozen=True)
class DateRangeFrom:
    """Generate a datetime within the range defined by two date fields on input.

    Use with typing.Annotated, e.g. Annotated[datetime, DateRangeFrom("start_date", "end_date")].
    When end <= start, returns start (no valid range to sample from).
    """

    start: str
    end: str


@dataclass(frozen=True)
class WhenInput:
    """Apply the inner link only when condition_field equals condition_value.

    Use with typing.Annotated, e.g. Annotated[str, WhenInput("include_status", True, FromInput("status"))].
    When the condition is not met, no override is applied and Polyfactory
    generates a value for the field.
    """

    condition_field: str
    condition_value: Any
    then_link: FromInput | DateRangeFrom


@dataclass(frozen=True)
class ComputedFrom:
    """Compute this field from other output fields in the same model.

    Use with typing.Annotated, e.g. Annotated[str, ComputedFrom(("first", "last"), lambda a, b: f"{a} {b}")].
    The fn receives dependency values in order: fn(*[resolved[f] for f in fields]).
    Dependencies must be resolved before this field (topological order).
    """

    fields: tuple[str, ...]
    fn: Callable[..., Any]


@dataclass(frozen=True)
class FromHeader:
    """Bind this output field to a request header by name.

    Use with typing.Annotated, e.g. Annotated[str, FromHeader("X-Request-Id")].
    Requires request context when resolving (used in request handlers).
    When the header is missing, no override is applied and Polyfactory generates a value.
    """

    name: str


@dataclass(frozen=True)
class FromCookie:
    """Bind this output field to a request cookie by name.

    Use with typing.Annotated, e.g. Annotated[str, FromCookie("session_id")].
    Requires request context when resolving (used in request handlers).
    When the cookie is missing, no override is applied and Polyfactory generates a value.
    """

    name: str


@dataclass(frozen=True)
class FromJsonFixture:
    """Override this field from a JSON file (optional input-aware pointer)."""

    path: str
    pointer: str = ""
    variant_from: str | None = None
    variants: Mapping[str, str] = field(default_factory=dict)
    strict: bool = False


@dataclass(frozen=True)
class FromNestedFixture:
    """Override this field from a list in a JSON file (index or where-match)."""

    path: str
    pointer: str
    index: int | None = None
    where: Mapping[str, str] | None = None
    strict: bool = False


def get_field_metadata(model_class: type, field_name: str) -> Any | None:
    """
    Extract dependency metadata from a Pydantic model field's Annotated type.

    Returns the first metadata that looks like a Semblance link (FromInput,
    DateRangeFrom, WhenInput, ComputedFrom, FromHeader, FromCookie,
    FromJsonFixture, FromNestedFixture) or a registered custom link.
    Returns None if no link metadata is found.
    """
    from typing import get_type_hints

    from semblance.plugins import is_registered

    model_field = getattr(model_class, "model_fields", {}).get(field_name)
    metadata = getattr(model_field, "metadata", ())
    if not metadata:
        try:
            hint = get_type_hints(model_class, include_extras=True).get(field_name)
        except (NameError, TypeError):
            return None
        metadata = getattr(hint, "__metadata__", ())

    for meta in metadata:
        if isinstance(
            meta,
            (
                FromInput,
                DateRangeFrom,
                WhenInput,
                ComputedFrom,
                FromHeader,
                FromCookie,
                FromJsonFixture,
                FromNestedFixture,
            ),
        ) or is_registered(meta):
            return meta
    return None

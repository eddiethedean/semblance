"""Record validated body fields without changing FastAPI dependency cache keys."""

from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Iterator
from contextlib import asynccontextmanager
from copy import copy
from email.message import Message
from functools import cached_property, wraps
from inspect import (
    isasyncgenfunction,
    isclass,
    iscoroutinefunction,
    isgeneratorfunction,
    signature,
)
from types import SimpleNamespace
from typing import Any

from fastapi import Request, Response
from fastapi.dependencies import utils
from fastapi.params import Body, Form
from fastapi.routing import APIRoute
from fastapi.utils import create_model_field, get_path_param_names
from pydantic import BaseModel

from semblance._routing import dependency_graph

_ANALYZE_USES_PATH_NAMES = (
    "path_param_names" in signature(utils.analyze_param).parameters
)
_PARAM_ALIASES = getattr(utils, "_get_param_aliases", None)
_VALIDATION_ALIAS = getattr(utils, "get_validation_alias", None)
_MISSING = object()


def _fastapi_validates_explicit_null() -> bool:
    # Older FastAPI releases substitute a default for both missing and null.
    field = create_model_field("body", Any, default="omitted")
    value, errors = utils._validate_value_with_model_field(
        field=field, value=None, values={}, loc=("body",)
    )
    return value is None and not errors


_VALIDATES_EXPLICIT_NULL = _fastapi_validates_explicit_null()


def _body_value_supplied(value: Any) -> bool:
    return value is not _MISSING and (value is not None or _VALIDATES_EXPLICIT_NULL)


def _decodes_json(route: APIRoute, request: Request) -> bool:
    content_type = request.headers.get("content-type")
    if not content_type:
        strict = getattr(route, "strict_content_type", False)
        return not getattr(strict, "value", strict)
    message = Message()
    message["content-type"] = content_type
    subtype = message.get_content_subtype()
    return message.get_content_maintype() == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


def _observe_call(
    call: Callable[..., Any], names: tuple[str, ...], supplied: set[str]
) -> Callable[..., Any]:
    def record(values: dict[str, Any]) -> None:
        for name in names:
            if isinstance(body := values.get(name), BaseModel):
                supplied.update(body.model_fields_set)

    target = call if isclass(call) else getattr(call, "__call__", call)
    observe: Callable[..., Any]
    if isasyncgenfunction(call) or isasyncgenfunction(target):

        async def async_generator(**values: Any) -> AsyncIterator[Any]:
            record(values)
            async with asynccontextmanager(call)(**values) as result:
                yield result

        observe = async_generator
    elif isgeneratorfunction(call) or isgeneratorfunction(target):

        def generator(**values: Any) -> Iterator[Any]:
            record(values)
            yield from call(**values)

        observe = generator
    elif iscoroutinefunction(call) or iscoroutinefunction(target):

        async def coroutine(**values: Any) -> Any:
            record(values)
            return await call(**values)

        observe = coroutine
    else:

        def synchronous(**values: Any) -> Any:
            record(values)
            return call(**values)

        observe = synchronous
    wrapper = wraps(call)(observe)
    wrapper.__signature__ = utils.get_typed_signature(call)  # type: ignore[attr-defined]
    return wrapper


class _ObservingOverrides:
    def __init__(self, route: APIRoute, request: Request, supplied: set[str]) -> None:
        self.path_names = get_path_param_names(route.path)
        self.embed = route._embed_body_fields
        self.provider = route.dependency_overrides_provider
        self.decodes_json = _decodes_json(route, request)
        self.request = request
        self.supplied = supplied
        self.bodies = {
            node.call: tuple(node.body_params)
            for node in dependency_graph(route.dependant)
        }

    def _override_fields(self, call: Callable[..., Any]) -> Iterator[Any]:
        # FastAPI resolves scopes and child dependencies when it builds the
        # effective graph. Here we only need the override's own parameters.
        for param in utils.get_typed_signature(call).parameters.values():
            path = (
                {"path_param_names": self.path_names}
                if _ANALYZE_USES_PATH_NAMES
                else {"is_path_param": param.name in self.path_names}
            )
            field = utils.analyze_param(
                param_name=param.name,
                annotation=param.annotation,
                value=param.default,
                **path,
            ).field
            if field is not None and isinstance(field.field_info, Body):
                yield field

    @cached_property
    def received_body(self) -> Any:
        # A dependency may read JSON even when FastAPI passes bytes to validation.
        if self.decodes_json:
            return getattr(self.request, "_json", _MISSING)
        return getattr(self.request, "_body", b"") or _MISSING

    def _supplied_body_names(self, fields: Iterable[Any]) -> tuple[str, ...]:
        received = self.received_body
        if not _body_value_supplied(received):
            return ()
        fields = tuple(fields)
        return tuple(
            field.name
            for field in fields
            if not isinstance(field.field_info, Form)
            and self._has_body_value(received, field, len(fields))
        )

    def _has_body_value(self, received: Any, field: Any, field_count: int) -> bool:
        embedded = self.embed or (
            _PARAM_ALIASES is not None and (field_count > 1 or field.field_info.embed)
        )
        if not embedded:
            return True
        if not isinstance(received, dict):
            return False
        if _PARAM_ALIASES is not None:
            aliases = tuple(alias for alias, _ in _PARAM_ALIASES(field))
        elif _VALIDATION_ALIAS is not None:
            aliases = (_VALIDATION_ALIAS(field),)
        else:
            aliases = (field.alias,)
        value = next(
            (received[alias] for alias in aliases if alias in received), _MISSING
        )
        return _body_value_supplied(value)

    @property
    def overrides(self) -> dict[Callable[..., Any], Callable[..., Any]]:
        return getattr(self.provider, "dependency_overrides", {})

    # Some FastAPI releases inspect overrides before resolving dependency values.
    def __contains__(self, original: object) -> bool:
        return original in self.overrides

    def __getitem__(self, original: Callable[..., Any]) -> Callable[..., Any]:
        return self.overrides[original]

    def get(
        self, original: Callable[..., Any], default: Callable[..., Any]
    ) -> Callable[..., Any]:
        call = self.overrides.get(original, default)
        fields = self.bodies.get(call)
        if fields is None:
            fields = self.bodies[call] = tuple(self._override_fields(call))
        names = self._supplied_body_names(fields)
        return _observe_call(call, names, self.supplied) if names else call


def observing_handler(
    route: APIRoute, request: Request, supplied: set[str]
) -> Callable[[Request], Coroutine[Any, Any, Response]]:
    # FastAPI resolves replacements under the original dependency's cache key.
    # Clone the effective route so the observer and its values are request-local.
    observed = copy(route)
    observed.dependency_overrides_provider = SimpleNamespace(
        dependency_overrides=_ObservingOverrides(route, request, supplied)
    )
    return APIRoute.get_route_handler(observed)

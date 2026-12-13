"""Record validated body fields without changing FastAPI dependency cache keys."""

from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager
from copy import copy
from functools import wraps
from inspect import (
    isasyncgenfunction,
    isclass,
    iscoroutinefunction,
    isgeneratorfunction,
)
from types import SimpleNamespace
from typing import Any

from fastapi import Request, Response
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant, get_typed_signature
from fastapi.params import Form
from fastapi.routing import APIRoute
from pydantic import BaseModel

from semblance._routing import dependency_graph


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
    wrapper.__signature__ = get_typed_signature(call)  # type: ignore[attr-defined]
    return wrapper


class _ObservingOverrides:
    def __init__(self, route: APIRoute, supplied: set[str]) -> None:
        self.path = route.path
        self.provider = route.dependency_overrides_provider
        self.supplied = supplied
        self.bodies = {
            node.call: self._body_names(node)
            for node in dependency_graph(route.dependant)
        }

    @staticmethod
    def _body_names(node: Dependant) -> tuple[str, ...]:
        return tuple(
            field.name
            for field in node.body_params
            if not isinstance(field.field_info, Form)
        )

    def get(
        self, original: Callable[..., Any], default: Callable[..., Any]
    ) -> Callable[..., Any]:
        overrides = getattr(self.provider, "dependency_overrides", {})
        call = overrides.get(original, default)
        names = self.bodies.get(call)
        if names is None:
            names = self._body_names(get_dependant(path=self.path, call=call))
            self.bodies[call] = names
        return _observe_call(call, names, self.supplied) if names else call


def observing_handler(
    route: APIRoute, supplied: set[str]
) -> Callable[[Request], Coroutine[Any, Any, Response]]:
    # FastAPI resolves replacements under the original dependency's cache key.
    # Clone the effective route so the observer and its values are request-local.
    observed = copy(route)
    observed.dependency_overrides_provider = SimpleNamespace(
        dependency_overrides=_ObservingOverrides(route, supplied)
    )
    return APIRoute.get_route_handler(observed)

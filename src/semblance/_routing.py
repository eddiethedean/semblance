"""Small FastAPI routing helpers shared by simulation and policy adapters."""

from collections.abc import Iterable, Iterator
from typing import cast

from fastapi import Request, routing
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute


def dependency_graph(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for child in dependant.dependencies:
        yield from dependency_graph(child)


def dependency_scopes(dependant: Dependant) -> list[str]:
    # FastAPI 0.115 stores inherited scopes in security_scopes.
    return list(
        dict.fromkeys(
            (
                *(getattr(dependant, "security_scopes", None) or ()),
                *(getattr(dependant, "parent_oauth_scopes", None) or ()),
                *(getattr(dependant, "own_oauth_scopes", None) or ()),
            )
        )
    )


def api_routes(routes: Iterable[BaseRoute]) -> Iterator[APIRoute]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif (candidates := getattr(route, "effective_candidates", None)) is not None:
            # Newer FastAPI resolves include_router() lazily.
            yield from api_routes(candidates())
        elif isinstance(getattr(route, "original_route", None), APIRoute):
            yield cast(APIRoute, route)


def matched_api_route(request: Request, fallback: APIRoute) -> APIRoute:
    effective = getattr(routing, "_get_scope_effective_route_context", None)
    return (effective(request.scope) if effective is not None else None) or fallback

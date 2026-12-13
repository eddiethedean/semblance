"""Small FastAPI routing helpers shared by simulation and policy adapters."""

from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextvars import ContextVar
from typing import Any, cast

from fastapi import Request, Response, routing
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Host, Match, Mount, Router
from starlette.types import Scope

sampling_response: ContextVar[bool] = ContextVar(
    "semblance_sampling_response", default=False
)


class NativeSampleRoute(APIRoute):
    """Skip native handlers when a JSON export request dispatches to them."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if sampling_response.get():
                return Response(status_code=404)
            return await handler(request)

        return handle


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


def matching_get_route(request: Request, local_path: str) -> BaseRoute | None:
    """Resolve a local path from the outer router without invoking the handler."""
    router: Router = request.scope.get("router", request.app.router)
    root_path = request.scope.get("root_path", "")
    scope: Scope = {
        **request.scope,
        "method": "GET",
        "path": root_path.rstrip("/") + local_path,
        "root_path": request.scope.get("app_root_path", root_path),
        "path_params": {},
    }
    routes = router.routes
    while True:
        for route in routes:
            match, child_scope = route.matches(scope)
            if match != Match.FULL:
                continue
            if not isinstance(route, (Mount, Host)):
                return route
            scope.update(child_scope)
            routes = route.routes
            break
        else:
            return None

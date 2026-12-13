"""Apply Semblance schema metadata and render an app's effective mount."""

from collections.abc import Sequence
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.routing import Route

from semblance._endpoint import EndpointSpec
from semblance._oauth_dependency import OAuthGuard
from semblance._route_signature import patch_request_schema
from semblance._routing import api_routes, dependency_graph, openapi_path
from semblance.security import (
    SecurityRuntime,
    _apply_security_schema,
    _patch_guard_security,
)


def install_openapi(
    app: FastAPI,
    specs: Sequence[EndpointSpec],
    runtime: SecurityRuntime | None,
) -> None:
    """Compose generated route documentation before rendering mount-specific URLs."""
    original = app.openapi
    bindings = {
        (spec.methods[0], openapi_path(spec.path)): spec._binding
        for spec in specs
        if spec._binding is not None
    }
    route_templates = {
        (method, openapi_path(spec.path)): spec.path
        for spec in specs
        for method in spec.methods
    }
    operations = {(method, spec.path) for spec in specs for method in spec.methods}
    request_root: ContextVar[str | None] = ContextVar(
        "semblance_openapi_root", default=None
    )

    def openapi() -> dict[str, Any]:
        document = original()
        if runtime is not None:
            _apply_security_schema(
                document,
                app,
                runtime.profile,
                applies_to=lambda method, path: (method, path) in operations,
                route_templates=route_templates,
            )
        patch_request_schema(document, bindings)
        paths = document.get("paths", {})
        for (method, path), binding in bindings.items():
            operation = paths.get(path, {}).get(method.lower())
            if operation is not None:
                _patch_guard_security(operation, binding.graph)
        return _render_mount(document, app, request_root.get())

    async def openapi_http(request: Request) -> JSONResponse:
        token = request_root.set(request.scope.get("root_path", ""))
        try:
            return JSONResponse(app.openapi())
        finally:
            request_root.reset(token)

    app.openapi = openapi  # type: ignore[method-assign]
    for index, route in enumerate(app.routes):
        if (
            isinstance(route, Route)
            and route.path == app.openapi_url
            and route.name == "openapi"
        ):
            app.routes[index] = Route(
                route.path,
                openapi_http,
                name=route.name,
                methods=route.methods,
                include_in_schema=False,
            )
            break


def _render_mount(
    document: dict[str, Any], app: FastAPI, root: str | None
) -> dict[str, Any]:
    root = (root if root is not None else app.root_path).rstrip("/")
    if not root:
        return document

    result = deepcopy(document)
    if app.root_path_in_servers:
        result["servers"] = [
            {"url": root},
            *(
                server
                for server in result.get("servers", [])
                if server.get("url") != root
            ),
        ]
    schemes = result.get("components", {}).get("securitySchemes", {})
    for route in api_routes(app.routes):
        for node in dependency_graph(route.dependant):
            guard = node.call
            if isinstance(guard, OAuthGuard):
                for flow in (
                    schemes.get(guard.scheme_name, {}).get("flows", {}).values()
                ):
                    for property_name in ("tokenUrl", "authorizationUrl"):
                        url = flow.get(property_name)
                        if isinstance(url, str):
                            # Multiple operations may share this guard.
                            original = (
                                guard.config.token_url
                                if property_name == "tokenUrl"
                                else guard.config.authorization_url
                            )
                            if original is not None:
                                flow[property_name] = root + original
    return result

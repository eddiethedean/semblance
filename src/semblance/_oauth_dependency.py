"""Scoped OAuth dependencies and mount-aware OpenAPI URLs."""

import re
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.openapi.models import (
    OAuthFlowAuthorizationCode,
    OAuthFlowClientCredentials,
    OAuthFlows,
)
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2, SecurityScopes
from starlette.routing import Route

from semblance._routing import api_routes, dependency_graph
from semblance.authorization import read_bearer_token
from semblance.oauth_http import _OAuthRouterConfig
from semblance.security import Principal


class OAuthGuard(OAuth2):
    def __init__(self, router: APIRouter) -> None:
        config = getattr(router, "_semblance_oauth", None)
        if not isinstance(config, _OAuthRouterConfig):
            raise TypeError(
                "require_oauth() needs a router created by Semblance's OAuth router factory"
            )
        self.config = config
        issuer = config.issuer
        scopes = {scope: scope for scope in issuer.scopes_supported}
        flows = OAuthFlows(
            clientCredentials=OAuthFlowClientCredentials(
                tokenUrl=config.token_url, scopes=scopes
            )
            if "client_credentials" in issuer.grant_types
            else None,
            authorizationCode=OAuthFlowAuthorizationCode(
                authorizationUrl=config.authorization_url,
                tokenUrl=config.token_url,
                scopes=scopes,
            )
            if config.authorization_url is not None
            else None,
        )
        scheme = "SemblanceOAuth2_" + re.sub(
            r"[^A-Za-z0-9._-]", "_", config.token_url.strip("/")
        )
        super().__init__(flows=flows, scheme_name=scheme)

    async def __call__(  # type: ignore[override]
        self, request: Request, security_scopes: SecurityScopes
    ) -> Principal:
        headers = request.headers.getlist("authorization")
        try:
            presented = read_bearer_token(headers)
        except ValueError:
            presented = None
        token = (
            self.config.issuer.resolve_access_token(presented) if presented else None
        )
        if token is None:
            raise HTTPException(
                401,
                "Authentication required or invalid",
                headers={
                    "WWW-Authenticate": 'Bearer error="invalid_token"'
                    if headers
                    else "Bearer"
                },
            )
        scopes = frozenset(token.scopes)
        if not set(security_scopes.scopes) <= scopes:
            raise HTTPException(
                403,
                "Permission denied",
                headers={"WWW-Authenticate": 'Bearer error="insufficient_scope"'},
            )
        return Principal(
            token.subject,
            kind="user" if token.user_authenticated else "service",
            scopes=scopes,
            client_ids=frozenset({token.client_id}),
        )


def install_oauth_openapi(app: FastAPI) -> None:
    """Render registered OAuth scheme URLs for the app's effective mount."""
    template = app.openapi
    request_root: ContextVar[str | None] = ContextVar(
        "semblance_openapi_root", default=None
    )

    def openapi() -> dict[str, Any]:
        document = template()
        root = request_root.get()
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

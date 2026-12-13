"""Scoped OAuth dependencies and mount-aware OpenAPI URLs."""

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.openapi.models import (
    OAuthFlowAuthorizationCode,
    OAuthFlowClientCredentials,
    OAuthFlows,
)
from fastapi.security import OAuth2, SecurityScopes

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

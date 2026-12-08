"""Foundry's Multipass routes and policy for the Semblance OAuth engine."""

from __future__ import annotations

from html import escape
from time import monotonic

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from semblance.oauth import ClientRegistration, OAuthEngine, OAuthError, OAuthPolicy
from semblance.oauth_http import OAuthPaths, create_oauth_router
from semblance_foundry.config import OAuthClientCredentials, OAuthPublicClient

AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
TOKEN_PATH = "/multipass/api/oauth2/token"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
_PATHS = OAuthPaths(AUTHORIZE_PATH, TOKEN_PATH, REVOKE_PATH)


def _authorization_error(exc: OAuthError) -> HTMLResponse:
    return HTMLResponse(
        f"<h1>{escape(exc.error)}</h1><p>{escape(exc.description)}</p>",
        status_code=400,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


class OAuthTokenIssuer:
    """Present one mock's OAuth engine through the Foundry interface."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials | OAuthPublicClient, ...],
        ttl: int,
        *,
        auto_approve: bool,
    ) -> None:
        registrations = tuple(
            ClientRegistration(
                client_id=client.client_id,
                client_secret=(
                    client.client_secret
                    if isinstance(client, OAuthClientCredentials)
                    else None
                ),
                redirect_uris=client.redirect_uris,
                scopes=client.scopes,
            )
            for client in clients
        )
        policy = OAuthPolicy(
            access_token_ttl=ttl,
            code_ttl=10 * 60,
            refresh_idle_ttl=30 * 24 * 60 * 60,
            refresh_grace=60,
            refresh_scope="offline_access",
        )
        self._engine = OAuthEngine(registrations, policy, clock=lambda: monotonic())
        self._auto_approve = auto_approve

    def handles(self, request: Request) -> bool:
        """Whether an enabled Multipass route handles its own authentication."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        if request.method == "GET":
            return path in (_PATHS.authorize, root + _PATHS.authorize)
        return request.method == "POST" and path in (
            _PATHS.token,
            root + _PATHS.token,
            _PATHS.revoke,
            root + _PATHS.revoke,
        )

    def accepts(self, token: str) -> bool:
        return self._engine.accepts(token)

    def router(self) -> APIRouter:
        return create_oauth_router(
            self._engine,
            paths=_PATHS,
            auto_approve=self._auto_approve,
            realm="semblance-foundry",
            authorization_error=_authorization_error,
        )

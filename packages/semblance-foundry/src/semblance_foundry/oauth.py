"""Foundry's Multipass routes and policy for the Semblance OAuth engine."""

from __future__ import annotations

from html import escape
from time import monotonic

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from semblance.oauth import ClientRegistration, OAuthEngine, OAuthError, OAuthPolicy
from semblance.oauth_http import (
    OAuthConsentRequest,
    OAuthConsentStore,
    OAuthPaths,
    create_oauth_router,
)
from semblance_foundry.config import (
    OAuthClientCredentials,
    OAuthConsentMode,
    OAuthPublicClient,
)

AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
TOKEN_PATH = "/multipass/api/oauth2/token"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
CONSENT_PATH = "/multipass/api/oauth2/consent"
_PATHS = OAuthPaths(AUTHORIZE_PATH, TOKEN_PATH, REVOKE_PATH)


def _authorization_error(exc: OAuthError) -> HTMLResponse:
    return HTMLResponse(
        f"<h1>{escape(exc.error)}</h1><p>{escape(exc.description)}</p>",
        status_code=400,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _consent_page(prompt: OAuthConsentRequest) -> HTMLResponse:
    action = escape(prompt.action_url, quote=True)
    scope_list = (
        "".join(f"<li>{escape(scope)}</li>" for scope in prompt.scopes)
        or "<li>No scopes requested</li>"
    )
    html = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>OAuth consent</title><main>"
        "<h1>Authorize this application?</h1>"
        f"<p>Application: <code>{escape(prompt.client_id)}</code></p>"
        f"<p>Requested permissions:</p><ul>{scope_list}</ul>"
        f'<form method="post" action="{action}">'
        f'<input type="hidden" name="transaction" value="{prompt.transaction_id}">'
        '<button type="submit" name="decision" value="allow">Allow</button> '
        '<button type="submit" name="decision" value="deny">Deny</button>'
        "</form></main></html>"
    )
    return HTMLResponse(html)


class OAuthTokenIssuer:
    """Present Multipass OAuth routes using shared consent and token handling."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials | OAuthPublicClient, ...],
        ttl: int,
        *,
        auto_approve: bool,
        consent_mode: OAuthConsentMode = "automatic",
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
        self._consent_mode = consent_mode
        self._consent_store = OAuthConsentStore()

    def handles(self, request: Request) -> bool:
        """Whether an enabled Multipass route handles its own authentication."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        if request.method == "GET":
            return path in (_PATHS.authorize, root + _PATHS.authorize)
        consent_route = self._consent_mode == "interactive" and path in (
            CONSENT_PATH,
            root + CONSENT_PATH,
        )
        return request.method == "POST" and (
            path
            in (
                _PATHS.token,
                root + _PATHS.token,
                _PATHS.revoke,
                root + _PATHS.revoke,
            )
            or consent_route
        )

    def accepts(self, token: str) -> bool:
        return self._engine.accepts(token)

    def router(self) -> APIRouter:
        """Build the Multipass routes on the shared OAuth implementation."""
        return create_oauth_router(
            self._engine,
            paths=_PATHS,
            consent_path=CONSENT_PATH,
            consent_store=self._consent_store,
            auto_approve=self._auto_approve,
            realm="semblance-foundry",
            authorization_error=_authorization_error,
            consent_page=(
                _consent_page if self._consent_mode == "interactive" else None
            ),
        )

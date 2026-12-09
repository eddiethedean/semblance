"""A fictional Bookshelf OAuth provider built from public Semblance APIs."""

from __future__ import annotations

from html import escape

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.oauth import (
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
)
from semblance.oauth_http import (
    OAuthConsentRequest,
    OAuthDiscoveryConfig,
    OAuthPaths,
    OAuthResponseFormatter,
    create_oauth_router,
)

CALLBACK_URL = "http://localhost:8000/callback"
PATHS = OAuthPaths(
    authorize="/identity/authorize",
    token="/identity/token",
    revoke="/identity/revoke",
)

issuer = OAuthEngine(
    clients=(
        ClientRegistration(
            client_id="bookshelf-service",
            client_secret="example-secret",
            scopes=("books:read",),
            grant_types=("client_credentials",),
        ),
        ClientRegistration(
            client_id="bookshelf-browser",
            redirect_uris=(CALLBACK_URL,),
            scopes=("books:read",),
            allow_client_credentials=False,
            grant_types=("authorization_code", "refresh_token"),
            client_authentication_methods=("none",),
        ),
    ),
    policy=OAuthPolicy(
        access_token_ttl=3600,
        code_ttl=600,
        refresh_idle_ttl=7 * 24 * 60 * 60,
        refresh_grace=30,
        refresh_scope="offline_access",
        grant_types=("client_credentials", "authorization_code", "refresh_token"),
    ),
)

_ERROR_SCHEMA = {
    "type": "object",
    "properties": {
        "code": {"type": "string"},
        "message": {"type": "string"},
    },
    "required": ["code", "message"],
}


def _format_error(error: OAuthError) -> dict[str, object]:
    return {"code": error.error, "message": error.description}


ERROR_FORMATTER = OAuthResponseFormatter(_format_error, _ERROR_SCHEMA)


def _consent_page(prompt: OAuthConsentRequest) -> HTMLResponse:
    scopes = "".join(f"<li>{escape(scope)}</li>" for scope in prompt.scopes)
    if not scopes:
        scopes = "<li>No scopes requested</li>"
    action = escape(prompt.action_url, quote=True)
    transaction = escape(prompt.transaction_id, quote=True)
    client_id = escape(prompt.client_id)
    return HTMLResponse(
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Bookshelf consent</title><main>"
        "<h1>Bookshelf access request</h1>"
        f"<p><strong>{client_id}</strong> requests:</p><ul>{scopes}</ul>"
        f"<form method='post' action='{action}'>"
        f"<input type='hidden' name='transaction' value='{transaction}'>"
        "<button name='decision' value='allow'>Allow</button>"
        "<button name='decision' value='deny'>Deny</button>"
        "</form></main></html>"
    )


class EmptyQuery(BaseModel):
    pass


class Book(BaseModel):
    title: str


api = SemblanceAPI()


@api.get("/books", input=EmptyQuery, output=list[Book], oauth=issuer, list_count=3)
def books() -> None:
    """A protected resource that accepts the provider's access tokens."""


app: FastAPI = api.as_fastapi()


@app.get("/callback")
def callback(
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
) -> dict[str, str | None]:
    """Display the authorization result for the manual local demo."""
    return {"code": code, "error": error, "state": state}


app.include_router(
    create_oauth_router(
        issuer,
        paths=PATHS,
        # A consent_page turns automatic approval into an interactive decision.
        auto_approve=True,
        consent_page=_consent_page,
        consent_path="/identity/consent",
        discovery=OAuthDiscoveryConfig(
            paths=("/.well-known/bookshelf-authorization-server",),
            issuer_path="/identity",
            additional_metadata={"provider_documentation": "https://books.example.test/oauth"},
        ),
        error_response_formatter=ERROR_FORMATTER,
    )
)

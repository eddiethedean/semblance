"""Databricks workspace OAuth endpoints backed by Semblance's OAuth engine."""

from __future__ import annotations

import base64
import binascii
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from semblance.oauth import (
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
)
from semblance_databricks.config import OAuthClientCredentials

ISSUER_PATH = "/oidc"
METADATA_PATH = f"{ISSUER_PATH}/.well-known/oauth-authorization-server"
TOKEN_PATH = f"{ISSUER_PATH}/v1/token"


def _invalid_client() -> OAuthError:
    return OAuthError("invalid_client", "Client authentication failed.")


def _client_credentials(
    request: Request, form: dict[str, str]
) -> tuple[str, str | None]:
    authorization = request.headers.get("authorization")
    if authorization is not None:
        scheme, separator, value = authorization.partition(" ")
        if not separator or scheme.lower() != "basic" or not value:
            raise _invalid_client()
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError, binascii.Error):
            raise _invalid_client() from None
        client_id, delimiter, secret = decoded.partition(":")
        if not delimiter or not client_id or not secret:
            raise _invalid_client()
        try:
            return unquote_to_bytes(client_id).decode("utf-8"), unquote_to_bytes(
                secret
            ).decode("utf-8")
        except UnicodeDecodeError:
            raise _invalid_client() from None

    client_id = form.get("client_id", "")
    secret = form.get("client_secret", "")
    if not client_id or not secret:
        raise _invalid_client()
    return client_id, secret


def _error_response(error: OAuthError, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error.error, "error_description": error.description},
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


class DatabricksOAuth:
    """Issue workspace client-credentials tokens for configured service principals."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials, ...],
        access_token_ttl: int,
    ) -> None:
        registrations = tuple(
            ClientRegistration(
                client_id=client.client_id,
                client_secret=client.client_secret,
                scopes=client.scopes,
            )
            for client in clients
        )
        self._engine = OAuthEngine(
            registrations,
            OAuthPolicy(
                access_token_ttl=access_token_ttl,
                code_ttl=600,
                refresh_idle_ttl=3600,
                refresh_grace=0,
            ),
        )
        self._scopes = tuple(
            sorted({scope for client in clients for scope in client.scopes})
        )

    def handles(self, request: Request) -> bool:
        """Identify discovery and token requests that must bypass bearer auth."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        return path in (METADATA_PATH, root + METADATA_PATH) or (
            request.method == "POST" and path in (TOKEN_PATH, root + TOKEN_PATH)
        )

    def accepts(self, token: str) -> bool:
        """Check whether a nonexpired OAuth access token belongs to this engine."""
        return self._engine.accepts(token)

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get(METADATA_PATH)
        async def metadata(request: Request) -> dict[str, object]:
            root = request.scope.get("root_path", "").rstrip("/")
            origin = str(request.base_url).rstrip("/")
            return {
                "issuer": f"{origin}{root}{ISSUER_PATH}",
                "token_endpoint": f"{origin}{root}{TOKEN_PATH}",
                "grant_types_supported": ["client_credentials"],
                "token_endpoint_auth_methods_supported": [
                    "client_secret_basic",
                    "client_secret_post",
                ],
                "scopes_supported": list(self._scopes),
            }

        @router.post(TOKEN_PATH)
        async def issue_token(request: Request) -> Response:
            try:
                if (
                    "application/x-www-form-urlencoded"
                    not in request.headers.get("content-type", "").lower()
                ):
                    raise OAuthError(
                        "invalid_request", "Expected form-encoded token parameters."
                    )
                entries = list((await request.form()).multi_items())
                form: dict[str, str] = {}
                for key, value in entries:
                    if not isinstance(value, str) or key in form:
                        raise OAuthError(
                            "invalid_request",
                            "Token parameters must be unique text values.",
                        )
                    form[key] = value
                if form.get("grant_type") != "client_credentials":
                    raise OAuthError(
                        "unsupported_grant_type",
                        "The requested grant is unsupported.",
                    )

                client_id, secret = _client_credentials(request, form)
                try:
                    client = self._engine.authenticate(client_id, secret)
                except OAuthError:
                    return _error_response(_invalid_client(), status_code=401)

                requested = tuple(dict.fromkeys(form.get("scope", "").split()))
                tokens = self._engine.issue_client_credentials(client, requested)
                return JSONResponse(
                    {
                        "access_token": tokens.access_token,
                        "token_type": "Bearer",
                        "expires_in": tokens.expires_in,
                        "scope": " ".join(tokens.scopes),
                    },
                    headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
                )
            except OAuthError as exc:
                return _error_response(exc)

        return router

"""Databricks workspace OAuth endpoints backed by Semblance's OAuth engine."""

from __future__ import annotations

from time import monotonic

from fastapi import APIRouter, Request

from semblance.oauth import (
    ClientRegistration,
    OAuthEngine,
    OAuthPolicy,
)
from semblance.oauth_http import create_client_credentials_router
from semblance_databricks.config import OAuthClientCredentials

ISSUER_PATH = "/oidc"
METADATA_PATH = f"{ISSUER_PATH}/.well-known/oauth-authorization-server"
TOKEN_PATH = f"{ISSUER_PATH}/v1/token"
_WORKSPACE_SCOPES = ("all-apis",)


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
                scopes=_WORKSPACE_SCOPES,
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
            clock=monotonic,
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
            return {
                "issuer": str(request.base_url.replace(path=root + ISSUER_PATH)),
                "token_endpoint": str(request.base_url.replace(path=root + TOKEN_PATH)),
                "grant_types_supported": ["client_credentials"],
                "token_endpoint_auth_methods_supported": [
                    "client_secret_basic",
                    "client_secret_post",
                ],
                "scopes_supported": list(_WORKSPACE_SCOPES),
            }

        router.include_router(
            create_client_credentials_router(
                self._engine, path=TOKEN_PATH, realm="semblance-databricks"
            )
        )
        return router

"""Databricks workspace OAuth endpoints backed by Semblance's OAuth engine."""

from __future__ import annotations

from time import monotonic

from fastapi import APIRouter, Request

from semblance.oauth import (
    ClientRegistration,
    OAuthEngine,
    OAuthPolicy,
)
from semblance.oauth_http import OAuthPaths, create_oauth_router
from semblance_databricks.config import OAuthClientCredentials

ISSUER_PATH = "/oidc"
METADATA_PATH = f"{ISSUER_PATH}/.well-known/oauth-authorization-server"
OPENID_CONFIGURATION_PATH = f"{ISSUER_PATH}/.well-known/openid-configuration"
AUTHORIZE_PATH = f"{ISSUER_PATH}/v1/authorize"
TOKEN_PATH = f"{ISSUER_PATH}/v1/token"
REVOKE_PATH = f"{ISSUER_PATH}/v1/revoke"
_WORKSPACE_SCOPES = ("all-apis", "offline_access")


class DatabricksOAuth:
    """Issue workspace client-credentials tokens for configured service principals."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials, ...],
        access_token_ttl: int,
        refresh_token_ttl: int,
        refresh_token_rotation: bool,
        absolute_session_ttl: int | None,
        *,
        basic_auth_form_encoded: bool = False,
    ) -> None:
        self._basic_auth_form_encoded = basic_auth_form_encoded
        registrations = tuple(
            ClientRegistration(
                client_id=client.client_id,
                client_secret=client.client_secret,
                redirect_uris=client.redirect_uris,
                scopes=_WORKSPACE_SCOPES,
                allow_client_credentials=client.allows_client_credentials,
            )
            for client in clients
        )
        self._engine = OAuthEngine(
            registrations,
            OAuthPolicy(
                access_token_ttl=access_token_ttl,
                code_ttl=600,
                refresh_idle_ttl=refresh_token_ttl,
                refresh_grace=0,
                refresh_scope="offline_access",
                rotate_refresh_tokens=refresh_token_rotation,
                refresh_absolute_ttl=absolute_session_ttl,
                allow_refresh_scope_in_client_credentials=False,
            ),
            clock=monotonic,
        )

    def handles(self, request: Request) -> bool:
        """Identify discovery and token requests that must bypass bearer auth."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        return path in (
            METADATA_PATH,
            root + METADATA_PATH,
            OPENID_CONFIGURATION_PATH,
            root + OPENID_CONFIGURATION_PATH,
            AUTHORIZE_PATH,
            root + AUTHORIZE_PATH,
        ) or (request.method == "POST" and path in (TOKEN_PATH, root + TOKEN_PATH))

    def accepts(self, token: str) -> bool:
        """Check that a nonexpired access token grants workspace API access."""
        return self._engine.accepts(token, ("all-apis",))

    def router(self) -> APIRouter:
        router = APIRouter()

        async def metadata(request: Request) -> dict[str, object]:
            root = request.scope.get("root_path", "").rstrip("/")
            return {
                "issuer": str(request.base_url.replace(path=root + ISSUER_PATH)),
                "authorization_endpoint": str(
                    request.base_url.replace(path=root + AUTHORIZE_PATH)
                ),
                "token_endpoint": str(request.base_url.replace(path=root + TOKEN_PATH)),
                "grant_types_supported": [
                    "authorization_code",
                    "refresh_token",
                    "client_credentials",
                ],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_basic",
                    "client_secret_post",
                ],
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": list(_WORKSPACE_SCOPES),
            }

        router.add_api_route(METADATA_PATH, metadata, methods=["GET"])
        router.add_api_route(OPENID_CONFIGURATION_PATH, metadata, methods=["GET"])
        router.include_router(
            create_oauth_router(
                self._engine,
                paths=OAuthPaths(AUTHORIZE_PATH, TOKEN_PATH, REVOKE_PATH),
                realm="semblance-databricks",
                include_revoke=False,
                basic_auth_form_encoded=self._basic_auth_form_encoded,
            )
        )
        return router

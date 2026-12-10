"""Databricks workspace OAuth endpoints backed by Semblance's OAuth engine."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from fastapi import APIRouter, Request

from semblance.oauth import (
    DEVICE_GRANT,
    ClientRegistration,
    OAuthAccess,
    OAuthEngine,
    OAuthGrantType,
    OAuthPolicy,
)
from semblance.oauth_http import (
    OAuthDeviceConfig,
    OAuthDiscoveryConfig,
    OAuthLoginConfig,
    OAuthPaths,
    create_oauth_router,
)
from semblance.oidc import OIDCProvider
from semblance_databricks.config import OAuthClientCredentials

ISSUER_PATH = "/oidc"
METADATA_PATH = f"{ISSUER_PATH}/.well-known/oauth-authorization-server"
OPENID_CONFIGURATION_PATH = f"{ISSUER_PATH}/.well-known/openid-configuration"
AUTHORIZE_PATH = f"{ISSUER_PATH}/v1/authorize"
TOKEN_PATH = f"{ISSUER_PATH}/v1/token"
JWKS_PATH = "/_semblance/oidc/jwks"
USERINFO_PATH = "/_semblance/oidc/userinfo"
CONSENT_PATH = f"{ISSUER_PATH}/v1/consent"
REVOKE_PATH = f"{ISSUER_PATH}/v1/revoke"
SIMULATOR_REVOKE_PATH = "/_semblance/oauth/revoke"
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
        login: OAuthLoginConfig | None = None,
        oidc: OIDCProvider | None = None,
        clock: Callable[[], float] | None = None,
        device: OAuthDeviceConfig | None = None,
        simulator_revocation: bool = False,
    ) -> None:
        self._login = login
        self._oidc = oidc
        self._device = device
        self._simulator_revocation = simulator_revocation
        self._basic_auth_form_encoded = basic_auth_form_encoded
        registrations = tuple(
            ClientRegistration(
                client_id=client.client_id,
                client_secret=client.client_secret,
                redirect_uris=client.redirect_uris,
                scopes=_WORKSPACE_SCOPES,
                allow_client_credentials=client.allows_client_credentials,
                grant_types=client.grant_types,
            )
            for client in clients
        )
        grants: tuple[OAuthGrantType, ...] = (
            "client_credentials",
            "authorization_code",
            "refresh_token",
        )
        if device is not None:
            grants = (*grants, DEVICE_GRANT)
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
                grant_types=grants,
            ),
            clock=clock or monotonic,
            oidc=oidc,
            client_subjects={
                c.client_id: c.subject for c in clients if c.subject is not None
            },
        )

    def handles(self, request: Request) -> bool:
        """Identify discovery and token requests that must bypass bearer auth."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        extra: set[str] = set()
        if self._oidc is not None:
            extra.update((JWKS_PATH, USERINFO_PATH))
        if self._simulator_revocation:
            extra.add(SIMULATOR_REVOKE_PATH)
        if self._login is not None:
            extra.add(CONSENT_PATH)
        if self._device is not None:
            extra.update(
                (self._device.authorization_path, self._device.verification_path)
            )
        if any(path in (endpoint, root + endpoint) for endpoint in extra):
            return True
        return path in (
            METADATA_PATH,
            root + METADATA_PATH,
            OPENID_CONFIGURATION_PATH,
            root + OPENID_CONFIGURATION_PATH,
            AUTHORIZE_PATH,
            root + AUTHORIZE_PATH,
        ) or (request.method == "POST" and path in (TOKEN_PATH, root + TOKEN_PATH))

    def resolve_access_token(self, token: str) -> OAuthAccess | None:
        return self._engine.resolve_access_token(token)

    def reset(self) -> None:
        self._engine.reset()

    def accepts(self, token: str) -> bool:
        """Check that a nonexpired access token grants workspace API access."""
        return self._engine.accepts(token, ("all-apis",))

    def router(self) -> APIRouter:
        return create_oauth_router(
            self._engine,
            paths=OAuthPaths(
                AUTHORIZE_PATH,
                TOKEN_PATH,
                SIMULATOR_REVOKE_PATH if self._simulator_revocation else REVOKE_PATH,
            ),
            realm="semblance-databricks",
            include_revoke=self._simulator_revocation,
            consent_path=CONSENT_PATH,
            login=self._login,
            device=self._device,
            jwks_path=JWKS_PATH,
            userinfo_path=USERINFO_PATH,
            basic_auth_form_encoded=self._basic_auth_form_encoded,
            discovery=OAuthDiscoveryConfig(
                paths=(METADATA_PATH, OPENID_CONFIGURATION_PATH),
                issuer_path=ISSUER_PATH,
            ),
        )

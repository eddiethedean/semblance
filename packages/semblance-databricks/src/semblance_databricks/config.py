"""Typed configuration for DatabricksMock."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from semblance.oauth import OAuthGrantType
from semblance.oauth_http import OAuthDeviceConfig, OAuthLoginConfig
from semblance.oidc import OIDCProvider
from semblance.security import SecurityProfile

AuthMode = Literal["disabled", "optional", "strict"]
ClockMode = Literal["virtual", "real"]
FailStage = Literal["before_validate", "before_write", "after_write"] | None


@dataclass(frozen=True)
class TokenGrant:
    """A token accepted in strict auth mode. Never log or echo ``token``."""

    token: str = field(repr=False)
    scopes: tuple[str, ...] = ()
    subject: str | None = None


@dataclass(frozen=True)
class OAuthClientCredentials:
    """A local Databricks OAuth app registration, public or confidential."""

    client_id: str
    client_secret: str | None = field(default=None, repr=False)
    redirect_uris: tuple[str, ...] = ()
    allow_client_credentials: bool | None = None
    subject: str | None = None
    grant_types: tuple[OAuthGrantType, ...] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not self.client_id or self.client_secret == "":
            raise ValueError(
                "OAuth clients require an ID and a nonempty secret if configured"
            )
        if (
            self.allow_client_credentials is not None
            and type(self.allow_client_credentials) is not bool
        ):
            raise ValueError("allow_client_credentials must be a boolean")
        if self.allow_client_credentials and self.client_secret is None:
            raise ValueError(
                "OAuth client-credentials grant requires a configured client secret"
            )

    @property
    def allows_client_credentials(self) -> bool:
        """Infer service-principal capability unless the registration overrides it."""
        if self.allow_client_credentials is not None:
            return self.allow_client_credentials
        return self.client_secret is not None and not self.redirect_uris


@dataclass
class DatabricksMockConfig:
    """Runtime options for a Databricks mock server."""

    seed: int | None = 42
    auth: AuthMode = "optional"
    tokens: tuple[TokenGrant, ...] = ()
    oauth_clients: tuple[OAuthClientCredentials, ...] = field(default=(), kw_only=True)
    oauth_access_token_ttl: int = field(default=3600, kw_only=True)
    oauth_refresh_token_ttl: int = field(default=604_800, kw_only=True)
    oauth_refresh_token_rotation: bool = field(default=False, kw_only=True)
    oauth_absolute_session_ttl: int | None = field(default=None, kw_only=True)
    oauth_basic_auth_form_encoded: bool = field(default=False, kw_only=True)
    error_rate: float = 0.0
    error_codes: list[int] | None = None
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    rate_limit: float | None = None
    default_page_size: int = 20
    max_page_size: int = 100
    clock: ClockMode = "virtual"
    org_id: str | None = "1234567890"
    fail_stage: FailStage = None
    dbfs_temp_dir: str | None = None
    dbfs_max_files: int = 100
    dbfs_max_bytes: int = 1_048_576
    max_json_body_bytes: int = 8 * 1024 * 1024

    security: SecurityProfile | None = field(default=None, kw_only=True)
    security_tenant: str | None = field(default=None, kw_only=True)
    oauth_login: OAuthLoginConfig | None = field(default=None, kw_only=True)
    oauth_oidc: OIDCProvider | None = field(default=None, kw_only=True)
    oauth_clock: Callable[[], float] | None = field(
        default=None, repr=False, kw_only=True
    )
    enforce_workspace_acls: bool = field(default=False, kw_only=True)
    jobs_in_folders_preview: bool = field(default=False, kw_only=True)
    oauth_device: OAuthDeviceConfig | None = field(default=None, kw_only=True)
    oauth_simulator_revocation: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if self.security is not None and self.auth != "optional":
            raise ValueError(
                "security profiles replace auth modes on vendor operations"
            )
        if self.security_tenant is not None and self.security is None:
            raise ValueError("security_tenant requires a security profile")
        if self.enforce_workspace_acls and self.security is None:
            raise ValueError("workspace ACL enforcement requires a security profile")
        if type(self.jobs_in_folders_preview) is not bool:
            raise ValueError("jobs_in_folders_preview must be a boolean")
        if (
            self.oauth_login
            or self.oauth_oidc
            or self.oauth_device
            or self.oauth_simulator_revocation
        ) and not self.oauth_clients:
            raise ValueError("OAuth features require configured OAuth clients")
        for field_name, size in (
            ("default_page_size", self.default_page_size),
            ("max_page_size", self.max_page_size),
        ):
            if type(size) is not int or size <= 0:
                raise ValueError(f"{field_name} must be a positive integer")
        if self.error_codes is None:
            self.error_codes = [500]
        if self.auth not in ("disabled", "optional", "strict"):
            raise ValueError(
                f"auth must be 'disabled', 'optional', or 'strict', got {self.auth!r}"
            )
        if self.clock not in ("virtual", "real"):
            raise ValueError("clock must be 'virtual' or 'real'")
        if type(self.max_json_body_bytes) is not int or self.max_json_body_bytes <= 0:
            raise ValueError("max_json_body_bytes must be a positive integer")
        if (
            type(self.oauth_access_token_ttl) is not int
            or self.oauth_access_token_ttl <= 0
        ):
            raise ValueError("oauth_access_token_ttl must be a positive integer")
        if (
            type(self.oauth_refresh_token_ttl) is not int
            or self.oauth_refresh_token_ttl < 300
            or self.oauth_refresh_token_ttl > 7_776_000
        ):
            raise ValueError(
                "oauth_refresh_token_ttl must be between 300 and 7776000 seconds"
            )
        if self.oauth_refresh_token_ttl < self.oauth_access_token_ttl:
            raise ValueError(
                "oauth_refresh_token_ttl must be at least oauth_access_token_ttl"
            )
        if type(self.oauth_refresh_token_rotation) is not bool:
            raise ValueError("oauth_refresh_token_rotation must be a boolean")
        if type(self.oauth_basic_auth_form_encoded) is not bool:
            raise ValueError("oauth_basic_auth_form_encoded must be a boolean")
        if self.oauth_absolute_session_ttl is not None and (
            type(self.oauth_absolute_session_ttl) is not int
            or self.oauth_absolute_session_ttl < self.oauth_refresh_token_ttl
            or self.oauth_absolute_session_ttl > 31_536_000
        ):
            raise ValueError(
                "oauth_absolute_session_ttl must be at least oauth_refresh_token_ttl and at most 31536000 seconds"
            )
        if (
            self.oauth_absolute_session_ttl is not None
            and not self.oauth_refresh_token_rotation
        ):
            raise ValueError(
                "oauth_absolute_session_ttl requires oauth_refresh_token_rotation"
            )
        if len({client.client_id for client in self.oauth_clients}) != len(
            self.oauth_clients
        ):
            raise ValueError("OAuth client IDs must be unique")
        if not 0.0 <= self.error_rate <= 1.0:
            raise ValueError("error_rate must be between 0 and 1")

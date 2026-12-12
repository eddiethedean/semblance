"""Typed configuration for FoundryMock."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from semblance.oauth_http import OAuthLoginConfig
from semblance.oidc import OIDCProvider
from semblance.security import SecurityProfile

AuthMode = Literal["disabled", "optional", "strict"]
OAuthConsentMode = Literal["automatic", "interactive"]


@dataclass(frozen=True)
class TokenGrant:
    """A token accepted in strict auth mode. Never log or echo ``token``."""

    token: str = field(repr=False)
    scopes: tuple[str, ...] = ()
    subject: str | None = None


@dataclass(frozen=True)
class OAuthClientCredentials:
    """A local OAuth client with an optional allow-list of request scopes."""

    client_id: str
    client_secret: str = field(repr=False)
    scopes: tuple[str, ...] | None = None
    redirect_uris: tuple[str, ...] = ()
    subject: str | None = None

    def __post_init__(self) -> None:
        if not self.client_id or not self.client_secret:
            raise ValueError("OAuth clients require a client ID and secret")
        _validate_redirect_uris(self.redirect_uris)


@dataclass(frozen=True)
class OAuthPublicClient:
    """A local public client that signs in with authorization code and PKCE."""

    client_id: str
    redirect_uris: tuple[str, ...]
    scopes: tuple[str, ...] | None = None
    subject: str | None = None

    def __post_init__(self) -> None:
        if not self.client_id or not self.redirect_uris:
            raise ValueError(
                "Public OAuth clients require a client ID and redirect URI"
            )
        _validate_redirect_uris(self.redirect_uris)


def _validate_redirect_uris(uris: tuple[str, ...]) -> None:
    for uri in uris:
        url = urlsplit(uri)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or "#" in uri
            or any(char.isspace() for char in uri)
        ):
            raise ValueError(
                "OAuth redirect URIs must be absolute HTTP(S) URLs without fragments or credentials"
            )
        try:
            url.port
        except ValueError:
            raise ValueError("OAuth redirect URI contains an invalid port") from None


@dataclass(frozen=True)
class FoundryProject:
    """Fixture ontology membership and allowed project roles."""

    name: str
    ontologies: frozenset[str]
    view_roles: frozenset[str]
    query_roles: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.ontologies or not all(self.ontologies):
            raise ValueError(
                "A Foundry fixture project requires a name and ontology IDs"
            )
        object.__setattr__(self, "ontologies", frozenset(self.ontologies))
        object.__setattr__(self, "view_roles", frozenset(self.view_roles))
        if self.query_roles is not None:
            object.__setattr__(self, "query_roles", frozenset(self.query_roles))


@dataclass
class FoundryMockConfig:
    """Runtime options for a Foundry mock server."""

    seed: int | None = 42
    auth: AuthMode = "optional"
    stateful: bool = True
    tokens: tuple[TokenGrant, ...] = ()
    error_rate: float = 0.0
    error_codes: list[int] | None = None
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    rate_limit: float | None = None
    default_page_size: int = 100
    max_page_size: int = 1000
    oauth_clients: tuple[OAuthClientCredentials | OAuthPublicClient, ...] = ()
    oauth_access_token_ttl: int = 3600
    oauth_auto_approve: bool = True
    oauth_consent_mode: OAuthConsentMode = "automatic"

    security: SecurityProfile | None = field(default=None, kw_only=True)
    security_projects: tuple[FoundryProject, ...] = field(default=(), kw_only=True)
    security_tenant: str | None = field(default=None, kw_only=True)
    oauth_login: OAuthLoginConfig | None = field(default=None, kw_only=True)
    oauth_oidc: OIDCProvider | None = field(default=None, kw_only=True)
    oauth_clock: Callable[[], float] | None = field(
        default=None, repr=False, kw_only=True
    )

    def __post_init__(self) -> None:
        if self.security is not None and self.auth != "optional":
            raise ValueError(
                "security profiles replace auth modes on vendor operations"
            )
        if self.security_projects and self.security is None:
            raise ValueError("security_projects requires a security profile")
        names = [project.name for project in self.security_projects]
        ontologies = [
            ontology
            for project in self.security_projects
            for ontology in project.ontologies
        ]
        if len(set(names)) != len(names) or len(set(ontologies)) != len(ontologies):
            raise ValueError(
                "Fixture projects and their ontology memberships must be unique"
            )
        if self.security_tenant is not None and self.security is None:
            raise ValueError("security_tenant requires a security profile")
        if (self.oauth_login or self.oauth_oidc) and not self.oauth_clients:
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
        if not 0.0 <= self.error_rate <= 1.0:
            raise ValueError("error_rate must be between 0 and 1")
        if (
            type(self.oauth_access_token_ttl) is not int
            or self.oauth_access_token_ttl <= 0
        ):
            raise ValueError("oauth_access_token_ttl must be a positive integer")
        if self.oauth_consent_mode not in ("automatic", "interactive"):
            raise ValueError("oauth_consent_mode must be 'automatic' or 'interactive'")
        if type(self.oauth_auto_approve) is not bool:
            raise ValueError("oauth_auto_approve must be a boolean")
        if len({client.client_id for client in self.oauth_clients}) != len(
            self.oauth_clients
        ):
            raise ValueError("OAuth client IDs must be unique")

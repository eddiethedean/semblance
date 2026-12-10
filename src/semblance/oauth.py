"""In-memory OAuth grants and token lifecycle, independent of HTTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from math import ceil
from threading import Lock
from time import monotonic
from typing import Final, Literal
from urllib.parse import urlsplit
from weakref import WeakSet

from semblance.oidc import OIDCProvider

__all__ = [
    "AuthenticatedClient",
    "AuthorizationRequest",
    "ClientRegistration",
    "DEVICE_GRANT",
    "OAuthAccess",
    "OAuthEngine",
    "OAuthError",
    "OAuthGrantType",
    "OAuthPolicy",
    "OAuthClientAuthenticationMethod",
    "TokenSet",
]

DEVICE_GRANT: Final = "urn:ietf:params:oauth:grant-type:device_code"
OAuthGrantType = Literal[
    "authorization_code",
    "client_credentials",
    "refresh_token",
    "urn:ietf:params:oauth:grant-type:device_code",
]
OAuthClientAuthenticationMethod = Literal[
    "none", "client_secret_basic", "client_secret_post"
]

_DEFAULT_GRANT_TYPES: tuple[OAuthGrantType, ...] = (
    "client_credentials",
    "authorization_code",
    "refresh_token",
)
_OAUTH_GRANT_TYPES = (*_DEFAULT_GRANT_TYPES, DEVICE_GRANT)
_DELEGATED_GRANT_TYPES = ("authorization_code", DEVICE_GRANT)
_OAUTH_CLIENT_AUTHENTICATION_METHODS: tuple[OAuthClientAuthenticationMethod, ...] = (
    "client_secret_basic",
    "client_secret_post",
    "none",
)
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


def _validate_options(
    value: tuple[str, ...],
    *,
    name: str,
    supported: tuple[str, ...],
    allow_empty: bool,
) -> None:
    if not isinstance(value, tuple) or (not allow_empty and not value):
        valid = False
    else:
        valid = not any(
            not isinstance(item, str) or item not in supported for item in value
        ) and len(set(value)) == len(value)
    if not valid:
        choices = ", ".join(supported)
        qualifier = "tuple" if allow_empty else "nonempty tuple"
        raise ValueError(f"{name} must be a {qualifier} of: {choices}")


@dataclass(frozen=True)
class OAuthPolicy:
    """Token lifetimes and capabilities for a local OAuth simulation."""

    access_token_ttl: int
    code_ttl: int
    refresh_idle_ttl: int
    refresh_grace: int
    refresh_scope: str | None = None
    rotate_refresh_tokens: bool = field(default=True, kw_only=True)
    refresh_absolute_ttl: int | None = field(default=None, kw_only=True)
    allow_refresh_scope_in_client_credentials: bool = field(default=True, kw_only=True)
    grant_types: tuple[OAuthGrantType, ...] = field(
        default=_DEFAULT_GRANT_TYPES, kw_only=True
    )
    client_authentication_methods: tuple[OAuthClientAuthenticationMethod, ...] = field(
        default=_OAUTH_CLIENT_AUTHENTICATION_METHODS, kw_only=True
    )

    def __post_init__(self) -> None:
        lifetimes = (self.access_token_ttl, self.code_ttl, self.refresh_idle_ttl)
        if any(type(value) is not int or value <= 0 for value in lifetimes):
            raise ValueError("OAuth token and code lifetimes must be positive integers")
        if type(self.refresh_grace) is not int or self.refresh_grace < 0:
            raise ValueError("OAuth refresh grace must be a nonnegative integer")
        if self.refresh_scope is not None and (
            not self.refresh_scope or any(char.isspace() for char in self.refresh_scope)
        ):
            raise ValueError("OAuth refresh scope must be a single nonempty scope")
        if type(self.rotate_refresh_tokens) is not bool:
            raise ValueError("OAuth refresh rotation must be a boolean")
        if type(self.allow_refresh_scope_in_client_credentials) is not bool:
            raise ValueError(
                "OAuth client-credentials refresh-scope policy must be a boolean"
            )
        _validate_options(
            self.grant_types,
            name="OAuth grant types",
            supported=_OAUTH_GRANT_TYPES,
            allow_empty=False,
        )
        if "refresh_token" in self.grant_types and not any(
            grant in self.grant_types for grant in _DELEGATED_GRANT_TYPES
        ):
            raise ValueError(
                "OAuth refresh-token grants require authorization-code or device-code grants"
            )
        _validate_options(
            self.client_authentication_methods,
            name="OAuth client authentication methods",
            supported=_OAUTH_CLIENT_AUTHENTICATION_METHODS,
            allow_empty=False,
        )
        if self.refresh_absolute_ttl is not None and (
            type(self.refresh_absolute_ttl) is not int
            or self.refresh_absolute_ttl < self.refresh_idle_ttl
        ):
            raise ValueError(
                "OAuth absolute refresh lifetime must be an integer at least as long as the idle lifetime"
            )
        if self.refresh_absolute_ttl is not None and not self.rotate_refresh_tokens:
            raise ValueError("OAuth absolute refresh lifetime requires token rotation")


@dataclass(frozen=True)
class ClientRegistration:
    """A local client registration. A missing secret designates a public client."""

    client_id: str
    client_secret: str | None = field(default=None, repr=False)
    redirect_uris: tuple[str, ...] = ()
    scopes: tuple[str, ...] | None = None
    allow_client_credentials: bool = True
    grant_types: tuple[OAuthGrantType, ...] | None = field(default=None, kw_only=True)
    client_authentication_methods: (
        tuple[OAuthClientAuthenticationMethod, ...] | None
    ) = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not self.client_id or self.client_secret == "":
            raise ValueError(
                "OAuth clients require an ID and a nonempty secret if configured"
            )
        if type(self.allow_client_credentials) is not bool:
            raise ValueError("OAuth client-credentials capability must be a boolean")
        if self.grant_types is not None:
            _validate_options(
                self.grant_types,
                name="OAuth client grant types",
                supported=_OAUTH_GRANT_TYPES,
                allow_empty=True,
            )
            if "authorization_code" in self.grant_types and not self.redirect_uris:
                raise ValueError(
                    "OAuth authorization-code clients require a registered redirect URI"
                )
            if "client_credentials" in self.grant_types and (
                self.client_secret is None or not self.allow_client_credentials
            ):
                raise ValueError(
                    "OAuth client-credentials grant requires a confidential client enabled for the grant"
                )
            if "refresh_token" in self.grant_types and not any(
                grant in self.grant_types for grant in _DELEGATED_GRANT_TYPES
            ):
                raise ValueError(
                    "OAuth client refresh-token grants require authorization-code or device-code grants"
                )
        if self.client_authentication_methods is not None:
            _validate_options(
                self.client_authentication_methods,
                name="OAuth client authentication methods",
                supported=_OAUTH_CLIENT_AUTHENTICATION_METHODS,
                allow_empty=True,
            )
            methods = set(self.client_authentication_methods)
            if self.client_secret is None and methods - {"none"}:
                raise ValueError(
                    "Public OAuth clients can only use the none authentication method"
                )
            if self.client_secret is not None and "none" in methods:
                raise ValueError(
                    "Confidential OAuth clients cannot use the none authentication method"
                )
        for uri in self.redirect_uris:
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
                raise ValueError(
                    "OAuth redirect URI contains an invalid port"
                ) from None


@dataclass(frozen=True, eq=False)
class AuthenticatedClient:
    """Client handle issued by one engine after authentication."""

    _client_id: str


@dataclass(frozen=True, eq=False)
class AuthorizationRequest:
    """Validated authorization request to approve before issuing a code."""

    client_id: str
    redirect_uri: str
    redirect_required: bool
    challenge: str
    scopes: tuple[str, ...]
    allow_refresh: bool
    nonce: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class TokenSet:
    """Issued local tokens and their access scope."""

    access_token: str = field(repr=False)
    expires_in: int
    scopes: tuple[str, ...]
    refresh_token: str | None = field(default=None, repr=False)
    id_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OAuthAccess:
    """Identity and grants attached to an active access token."""

    subject: str
    client_id: str
    scopes: tuple[str, ...]
    expires_at: float
    user_authenticated: bool
    credential_id: str


@dataclass(frozen=True)
class _AuthorizationCode:
    request: AuthorizationRequest
    expires_at: float
    subject: str
    user_authenticated: bool


@dataclass
class _RefreshGrant:
    client_id: str
    scopes: tuple[str, ...]
    subject: str
    user_authenticated: bool
    expires_at: float = 0
    absolute_expires_at: float | None = None
    refresh_token: str = ""
    access_token: str = ""
    revoked: bool = False
    cleanup_at: float = 0
    refresh_history_expired: bool = False
    refresh_token_ids: set[str] = field(default_factory=set)
    access_token_ids: set[str] = field(default_factory=set)


@dataclass
class _RefreshToken:
    grant: _RefreshGrant
    used_at: float | None = None


@dataclass(frozen=True)
class _AccessToken:
    client_id: str
    subject: str
    expires_at: float
    grant: _RefreshGrant | None
    scopes: tuple[str, ...]
    user_authenticated: bool
    credential_id: str = field(default_factory=lambda: secrets.token_hex(16))


class _GrantExpiryQueue:
    """An indexed min-heap with one mutable deadline per refresh grant."""

    def __init__(self) -> None:
        self._grants: list[_RefreshGrant] = []
        self._positions: dict[int, int] = {}

    def schedule(self, grant: _RefreshGrant) -> None:
        key = id(grant)
        position = self._positions.get(key)
        if position is None:
            position = len(self._grants)
            self._grants.append(grant)
            self._positions[key] = position
        self._move_up(position)
        self._move_down(self._positions[key])

    def remove(self, grant: _RefreshGrant) -> None:
        position = self._positions.pop(id(grant), None)
        if position is None:
            return
        last = self._grants.pop()
        if position == len(self._grants):
            return
        self._grants[position] = last
        self._positions[id(last)] = position
        self._move_up(position)
        self._move_down(self._positions[id(last)])

    def pop_expired(self, now: float) -> list[_RefreshGrant]:
        expired = []
        while self._grants and self._grants[0].cleanup_at <= now:
            grant = self._grants[0]
            self.remove(grant)
            expired.append(grant)
        return expired

    def _move_up(self, position: int) -> None:
        while position:
            parent = (position - 1) // 2
            if self._key(self._grants[parent]) <= self._key(self._grants[position]):
                break
            self._swap(parent, position)
            position = parent

    def _move_down(self, position: int) -> None:
        length = len(self._grants)
        while (child := position * 2 + 1) < length:
            right = child + 1
            if right < length and self._key(self._grants[right]) < self._key(
                self._grants[child]
            ):
                child = right
            if self._key(self._grants[position]) <= self._key(self._grants[child]):
                break
            self._swap(position, child)
            position = child

    def _swap(self, first: int, second: int) -> None:
        self._grants[first], self._grants[second] = (
            self._grants[second],
            self._grants[first],
        )
        self._positions[id(self._grants[first])] = first
        self._positions[id(self._grants[second])] = second

    @staticmethod
    def _key(grant: _RefreshGrant) -> tuple[float, int]:
        return grant.cleanup_at, id(grant)


class OAuthError(Exception):
    """An OAuth protocol error independent of the HTTP response format."""

    def __init__(self, error: str, description: str) -> None:
        self.error = error
        self.description = description
        super().__init__(error)


def _invalid_grant() -> OAuthError:
    return OAuthError("invalid_grant", "The grant is invalid or expired.")


class OAuthEngine:
    """Manage client registrations and in-memory token state for a local simulation."""

    def __init__(
        self,
        clients: tuple[ClientRegistration, ...],
        policy: OAuthPolicy,
        *,
        clock: Callable[[], float] = monotonic,
        client_subjects: Mapping[str, str] | None = None,
        oidc: OIDCProvider | None = None,
    ) -> None:
        self._clients = {client.client_id: client for client in clients}
        if len(self._clients) != len(clients):
            raise ValueError("OAuth client IDs must be unique")
        self._client_handles = {
            client_id: AuthenticatedClient(client_id) for client_id in self._clients
        }
        self._policy = policy
        self._clock = clock
        self._oidc = oidc
        self._client_subjects = dict(client_subjects or {})
        if any(
            client_id not in self._clients or not subject
            for client_id, subject in self._client_subjects.items()
        ):
            raise ValueError(
                "OAuth client subjects require a registered client and nonempty subject"
            )
        for client in clients:
            methods = client.client_authentication_methods
            if methods is not None and not set(methods).issubset(
                policy.client_authentication_methods
            ):
                raise ValueError(
                    "OAuth client authentication methods must be supported by the issuer"
                )
            if self.grant_types_for_client(client.client_id) and not (
                self.client_authentication_methods_for(client.client_id)
            ):
                raise ValueError(
                    "OAuth clients with enabled grants require a compatible authentication method"
                )
        # Denied requests can be discarded by the caller without retaining state.
        self._prepared: WeakSet[AuthorizationRequest] = WeakSet()
        self._codes: dict[str, _AuthorizationCode] = {}
        self._tokens: OrderedDict[str, _AccessToken] = OrderedDict()
        # Keep access token handles for revocation after bearer validation expires.
        self._access_grants: dict[str, _RefreshGrant] = {}
        self._refresh_tokens: dict[str, _RefreshToken] = {}
        self._grant_expirations = _GrantExpiryQueue()
        self._lock = Lock()
        self._generation = 0

    def reset(self) -> None:
        """Clear outstanding codes, grants and tokens without changing registrations."""
        with self._lock:
            self._generation += 1
            self._prepared.clear()
            self._codes.clear()
            self._tokens.clear()
            self._access_grants.clear()
            self._refresh_tokens.clear()
            self._grant_expirations = _GrantExpiryQueue()

    def _current_generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def oidc(self) -> OIDCProvider | None:
        """Return the optional signed-token provider."""
        return self._oidc

    def now(self) -> float:
        """Return the issuer's simulation time."""
        return self._clock()

    @property
    def refresh_scope(self) -> str | None:
        """Return the policy scope used by the HTTP layer to request refresh tokens."""
        return self._policy.refresh_scope

    @property
    def grant_types(self) -> tuple[OAuthGrantType, ...]:
        """Return the grant types enabled by this issuer."""
        return self._policy.grant_types

    @property
    def client_authentication_methods(
        self,
    ) -> tuple[OAuthClientAuthenticationMethod, ...]:
        """Return the client authentication methods enabled by this issuer."""
        return self._policy.client_authentication_methods

    @property
    def scopes_supported(self) -> tuple[str, ...]:
        """Return the ordered set of scopes configured for this issuer."""
        scopes = dict.fromkeys(
            scope
            for client in self._clients.values()
            for scope in (client.scopes or ())
        )
        if self._policy.refresh_scope is not None:
            scopes.setdefault(self._policy.refresh_scope, None)
        if self.oidc is not None:
            scopes.setdefault("openid", None)
        return tuple(scopes)

    def grant_types_for_client(self, client_id: str) -> tuple[OAuthGrantType, ...]:
        """Return the enabled grant types usable by one registered client."""
        client = self._clients.get(client_id)
        if client is None:
            raise OAuthError("unauthorized_client", "Unknown OAuth client.")
        return tuple(
            grant
            for grant in self._policy.grant_types
            if self._client_supports_grant(client, grant)
        )

    def client_authentication_methods_for(
        self, client_id: str
    ) -> tuple[OAuthClientAuthenticationMethod, ...]:
        """Return issuer methods compatible with one registered client's type."""
        client = self._clients.get(client_id)
        if client is None:
            raise OAuthError("unauthorized_client", "Unknown OAuth client.")
        methods = client.client_authentication_methods
        if methods is None:
            compatible = (
                {"none"}
                if client.client_secret is None
                else {"client_secret_basic", "client_secret_post"}
            )
            return tuple(
                method
                for method in self._policy.client_authentication_methods
                if method in compatible
            )
        return methods

    def authenticate(
        self,
        client_id: str,
        secret: str | None,
        *,
        method: OAuthClientAuthenticationMethod | None = None,
    ) -> AuthenticatedClient:
        """Return this engine's client handle after verifying its credentials."""
        client = self._clients.get(client_id)
        if method is None and client is not None:
            available = self.client_authentication_methods_for(client_id)
            if secret is None:
                method = "none" if "none" in available else None
            elif "client_secret_post" in available:
                method = "client_secret_post"
            elif "client_secret_basic" in available:
                method = "client_secret_basic"
            else:
                method = None
        if (
            client is not None
            and method is not None
            and method in self._policy.client_authentication_methods
            and method in self.client_authentication_methods_for(client_id)
        ):
            registered_secret = client.client_secret
            if method == "none":
                if registered_secret is None and secret is None:
                    return self._client_handles[client_id]
            elif (
                registered_secret is not None
                and secret is not None
                and hmac.compare_digest(
                    secret.encode("utf-8"), registered_secret.encode("utf-8")
                )
            ):
                return self._client_handles[client_id]
        raise OAuthError("invalid_client", "Invalid client credentials.")

    def _client_supports_grant(
        self, client: ClientRegistration, grant_type: OAuthGrantType
    ) -> bool:
        if client.grant_types is not None:
            return grant_type in client.grant_types
        if grant_type == DEVICE_GRANT:
            return False
        if grant_type == "client_credentials":
            return client.client_secret is not None and client.allow_client_credentials
        if grant_type == "authorization_code":
            return bool(client.redirect_uris)
        # Legacy registrations could receive refresh tokens through an
        # authorization-code grant. A configured refresh scope controls how the
        # HTTP layer requests one, while direct engine callers may request it.
        return bool(client.redirect_uris)

    def _require_grant(
        self, client: ClientRegistration, grant_type: OAuthGrantType
    ) -> None:
        if grant_type not in self._policy.grant_types:
            raise OAuthError(
                "unsupported_grant_type", "The requested grant is unsupported."
            )
        if not self._client_supports_grant(client, grant_type):
            raise OAuthError(
                "unauthorized_client", "This client is not enabled for this grant."
            )

    def _require_client(self, handle: AuthenticatedClient) -> ClientRegistration:
        if (
            not isinstance(handle, AuthenticatedClient)
            or self._client_handles.get(handle._client_id) is not handle
        ):
            raise OAuthError(
                "invalid_client", "The client must authenticate with this server."
            )
        return self._clients[handle._client_id]

    def _validate_scopes(
        self,
        client: ClientRegistration,
        requested: tuple[str, ...],
        *,
        use_defaults: bool = True,
    ) -> tuple[str, ...]:
        selected = requested or (client.scopes or ()) if use_defaults else requested
        scopes = tuple(
            scope
            for scope in dict.fromkeys(selected)
            if scope != self._policy.refresh_scope
        )
        allowed = set(client.scopes or ())
        if self.oidc is not None:
            allowed.add("openid")
        if client.scopes is not None and not set(scopes).issubset(allowed):
            raise OAuthError("invalid_scope", "The client cannot request those scopes.")
        return scopes

    def authorization_redirect(
        self, *, client_id: str, redirect_uri: str | None
    ) -> str:
        """Resolve an exact registered callback, requiring it when ambiguous."""
        client = self._clients.get(client_id)
        if client is None or not client.redirect_uris:
            raise OAuthError("unauthorized_client", "Unknown or unauthorized client.")
        if redirect_uri is None:
            if len(set(client.redirect_uris)) != 1:
                raise OAuthError(
                    "invalid_request",
                    "The redirect URI is required when multiple callbacks are registered.",
                )
            return client.redirect_uris[0]
        if redirect_uri not in client.redirect_uris:
            raise OAuthError("invalid_request", "The redirect URI is not registered.")
        return redirect_uri

    def prepare_authorization(
        self,
        *,
        client_id: str,
        redirect_uri: str | None,
        response_type: str | None,
        challenge: str,
        challenge_method: str | None,
        requested_scopes: tuple[str, ...] = (),
        allow_refresh: bool = False,
        nonce: str | None = None,
    ) -> AuthorizationRequest:
        """Validate a PKCE request and bind its redirect, client, and scopes."""
        if "authorization_code" not in self._policy.grant_types:
            raise OAuthError(
                "unsupported_response_type", "Authorization-code grants are disabled."
            )
        callback = self.authorization_redirect(
            client_id=client_id, redirect_uri=redirect_uri
        )
        client = self._clients[client_id]
        self._require_grant(client, "authorization_code")
        if response_type != "code":
            raise OAuthError("unsupported_response_type", "Use response_type=code.")
        if challenge_method != "S256" or not _CHALLENGE.fullmatch(challenge):
            raise OAuthError(
                "invalid_request", "A valid S256 PKCE challenge is required."
            )
        scopes = self._validate_scopes(client, requested_scopes)
        allow_refresh = allow_refresh and "refresh_token" in self._policy.grant_types
        allow_refresh = allow_refresh and self._client_supports_grant(
            client, "refresh_token"
        )
        if allow_refresh and self._policy.refresh_scope is not None:
            scopes = (*scopes, self._policy.refresh_scope)
        request = AuthorizationRequest(
            client_id,
            callback,
            redirect_uri is not None,
            challenge,
            scopes,
            allow_refresh,
            nonce,
        )
        with self._lock:
            self._prepared.add(request)
        return request

    def issue_code(
        self, request: AuthorizationRequest, *, subject: str | None = None
    ) -> str:
        """Consume an approved, prepared request and issue its one-time code."""
        with self._lock:
            if request not in self._prepared:
                raise OAuthError(
                    "invalid_request", "Authorization must be prepared by this server."
                )
            if self.oidc is not None and "openid" in request.scopes and not subject:
                raise OAuthError(
                    "login_required", "OpenID Connect requires a fixture user."
                )
            self._prepared.remove(request)
            code = secrets.token_urlsafe(32)
            now = self._clock()
            while self._codes:
                oldest = next(iter(self._codes))
                if self._codes[oldest].expires_at > now:
                    break
                del self._codes[oldest]
            self._codes[code] = _AuthorizationCode(
                request,
                now + self._policy.code_ttl,
                subject or self._client_subject(request.client_id),
                bool(subject),
            )
        return code

    def exchange_code(
        self,
        handle: AuthenticatedClient,
        *,
        code: str,
        verifier: str,
        redirect_uri: str | None,
        scopes: tuple[str, ...] | None,
    ) -> TokenSet:
        """Exchange a client-bound code and PKCE verifier for a token set."""
        client = self._require_client(handle)
        if not code or not verifier:
            raise OAuthError("invalid_request", "code and code_verifier are required.")
        self._require_grant(client, "authorization_code")
        with self._lock:
            now = self._clock()
            self._cleanup_expired_grants(now)
            pending = self._codes.get(code)
            if pending is None or pending.expires_at <= now:
                raise _invalid_grant()
            request = pending.request
            if request.client_id != client.client_id:
                raise _invalid_grant()
            if (
                request.redirect_required or redirect_uri is not None
            ) and redirect_uri != request.redirect_uri:
                raise _invalid_grant()
            if not _VERIFIER.fullmatch(verifier):
                raise _invalid_grant()
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            )
            if not hmac.compare_digest(
                challenge.rstrip(b"="), request.challenge.encode("ascii")
            ):
                raise _invalid_grant()
            if scopes is not None and set(scopes) != set(request.scopes):
                raise OAuthError(
                    "invalid_scope", "The scope must match the original grant."
                )
            del self._codes[code]

            tokens = self._issue_delegated(
                client.client_id,
                pending.subject,
                request.scopes,
                now,
                request.allow_refresh,
                user_authenticated=pending.user_authenticated,
            )
            if self.oidc is not None and "openid" in request.scopes:
                return TokenSet(
                    tokens.access_token,
                    tokens.expires_in,
                    tokens.scopes,
                    tokens.refresh_token,
                    self.oidc.issue_identity(
                        pending.subject,
                        client.client_id,
                        self._policy.access_token_ttl,
                        request.nonce,
                    ),
                )
            return tokens

    def _client_subject(self, client_id: str) -> str:
        return self._client_subjects.get(client_id, client_id)

    def _require_device_client(self, handle: AuthenticatedClient) -> ClientRegistration:
        client = self._require_client(handle)
        self._require_grant(client, DEVICE_GRANT)
        return client

    def device_scopes(
        self,
        handle: AuthenticatedClient,
        requested: tuple[str, ...],
        *,
        use_defaults: bool = True,
    ) -> tuple[str, ...]:
        """Validate requested device-code scopes for an eligible client."""
        client = self._require_device_client(handle)
        scopes = self._validate_scopes(client, requested, use_defaults=use_defaults)
        if (
            self.refresh_scope is not None
            and self.refresh_scope in requested
            and "refresh_token" in self.grant_types_for_client(client.client_id)
        ):
            return (*scopes, self.refresh_scope)
        return scopes

    def issue_device_token(
        self,
        handle: AuthenticatedClient,
        *,
        subject: str,
        scopes: tuple[str, ...],
        generation: int,
    ) -> TokenSet:
        """Issue tokens after the local device store verifies its user approval."""
        client = self._require_client(handle)
        if not subject:
            raise ValueError("A device grant requires its approved subject")
        scopes = self.device_scopes(handle, scopes, use_defaults=False)
        with self._lock:
            if self._generation != generation:
                raise _invalid_grant()
            now = self._clock()
            self._cleanup_expired_grants(now)
            return self._issue_delegated(
                client.client_id,
                subject,
                scopes,
                now,
                self.refresh_scope in scopes,
                user_authenticated=True,
            )

    def _issue_delegated(
        self,
        client_id: str,
        subject: str,
        scopes: tuple[str, ...],
        now: float,
        allow_refresh: bool,
        *,
        user_authenticated: bool,
    ) -> TokenSet:
        if allow_refresh:
            absolute_ttl = self._policy.refresh_absolute_ttl
            grant = _RefreshGrant(
                client_id,
                scopes,
                subject,
                user_authenticated,
                absolute_expires_at=None
                if absolute_ttl is None
                else now + absolute_ttl,
            )
            self._rotate(grant, now)
            return self._refresh_result(grant, now, scopes)
        token = self._issue(
            client_id,
            now,
            scopes,
            subject=subject,
            user_authenticated=user_authenticated,
        )
        return TokenSet(token, self._policy.access_token_ttl, scopes)

    def issue_client_credentials(
        self, handle: AuthenticatedClient, requested_scopes: tuple[str, ...]
    ) -> TokenSet:
        """Issue an access token for an authenticated confidential client."""
        client = self._require_client(handle)
        self._require_grant(client, "client_credentials")
        if client.client_secret is None:
            raise OAuthError(
                "unauthorized_client", "This client is not enabled for this grant."
            )
        if (
            not self._policy.allow_refresh_scope_in_client_credentials
            and self._policy.refresh_scope in requested_scopes
        ):
            raise OAuthError(
                "invalid_scope", "Refresh scopes require an authorization-code grant."
            )
        scopes = self._validate_scopes(client, requested_scopes)
        if self.oidc is not None and "openid" in scopes:
            if "openid" in requested_scopes:
                raise OAuthError(
                    "invalid_scope", "The openid scope requires user authorization."
                )
            scopes = tuple(scope for scope in scopes if scope != "openid")
        with self._lock:
            now = self._clock()
            self._cleanup_expired_grants(now)
            token = self._issue(
                client.client_id,
                now,
                scopes,
                subject=self._client_subject(client.client_id),
            )
            return TokenSet(token, self._policy.access_token_ttl, scopes)

    def accepts(self, token: str, required_scopes: tuple[str, ...] = ()) -> bool:
        """Return whether this engine accepts the token for the required scopes."""
        access = self.resolve_access_token(token)
        return access is not None and set(required_scopes).issubset(access.scopes)

    def resolve_access_token(
        self, token: str, *, client: AuthenticatedClient | None = None
    ) -> OAuthAccess | None:
        """Resolve an active access token and optionally require its owning client."""
        client_id = None if client is None else self._require_client(client).client_id
        with self._lock:
            now = self._clock()
            access = self._tokens.get(token)
            if access is None:
                return None
            if not self._access_active(access, now):
                del self._tokens[token]
                return None
            if client_id is not None and access.client_id != client_id:
                return None
            if self.oidc is not None and self.oidc.verify_access(token) is None:
                return None
            return OAuthAccess(
                access.subject,
                access.client_id,
                access.scopes,
                access.expires_at,
                access.user_authenticated,
                access.credential_id,
            )

    @staticmethod
    def _access_active(access: _AccessToken, now: float) -> bool:
        return access.expires_at > now and (
            access.grant is None or not access.grant.revoked
        )

    def _issue(
        self,
        client_id: str,
        now: float,
        scopes: tuple[str, ...],
        grant: _RefreshGrant | None = None,
        *,
        subject: str,
        user_authenticated: bool = False,
    ) -> str:
        # All access tokens have the same lifetime, in insertion order.
        while self._tokens:
            oldest = next(iter(self._tokens))
            if self._access_active(self._tokens[oldest], now):
                break
            del self._tokens[oldest]
        token = (
            secrets.token_urlsafe(32)
            if self.oidc is None
            else self.oidc.issue_access(
                subject, client_id, scopes, self._policy.access_token_ttl
            )
        )
        self._tokens[token] = _AccessToken(
            client_id,
            subject,
            now + self._policy.access_token_ttl,
            grant,
            scopes,
            user_authenticated,
        )
        if grant is not None:
            self._access_grants[token] = grant
            grant.access_token_ids.add(token)
        return token

    def _rotate(self, grant: _RefreshGrant, now: float) -> None:
        grant.refresh_token = secrets.token_urlsafe(32)
        grant.access_token = ""
        grant.expires_at = self._refresh_expiry(now, grant)
        self._refresh_tokens[grant.refresh_token] = _RefreshToken(grant)
        grant.refresh_token_ids.add(grant.refresh_token)
        self._schedule_grant_cleanup(grant)

    def _schedule_grant_cleanup(self, grant: _RefreshGrant) -> None:
        grant.cleanup_at = grant.expires_at
        self._grant_expirations.schedule(grant)

    def _cleanup_expired_grants(self, now: float) -> None:
        for grant in self._grant_expirations.pop_expired(now):
            if not grant.refresh_history_expired:
                for token in grant.refresh_token_ids:
                    self._refresh_tokens.pop(token, None)
                grant.refresh_token_ids.clear()
                grant.refresh_history_expired = True
            for token in tuple(grant.access_token_ids):
                self._access_grants.pop(token, None)
                access = self._tokens.get(token)
                if access is None or access.expires_at <= now:
                    self._tokens.pop(token, None)
                    grant.access_token_ids.discard(token)
            if grant.access_token_ids:
                grant.cleanup_at = max(
                    self._tokens[token].expires_at for token in grant.access_token_ids
                )
                self._grant_expirations.schedule(grant)

    def _discard_grant(self, grant: _RefreshGrant) -> None:
        self._grant_expirations.remove(grant)
        for token in grant.refresh_token_ids:
            self._refresh_tokens.pop(token, None)
        for token in grant.access_token_ids:
            self._access_grants.pop(token, None)
            self._tokens.pop(token, None)
        grant.refresh_token_ids.clear()
        grant.access_token_ids.clear()

    def _refresh_expiry(self, now: float, grant: _RefreshGrant) -> float:
        expiry = now + self._policy.refresh_idle_ttl
        if grant.absolute_expires_at is not None:
            expiry = min(expiry, grant.absolute_expires_at)
        return expiry

    def refresh(
        self,
        handle: AuthenticatedClient,
        token: str,
        requested_scopes: tuple[str, ...] = (),
    ) -> TokenSet:
        """Rotate a refresh token and optionally narrow the new access scope."""
        client = self._require_client(handle)
        if not token:
            raise OAuthError("invalid_request", "refresh_token is required.")
        self._require_grant(client, "refresh_token")
        with self._lock:
            now = self._clock()
            self._cleanup_expired_grants(now)
            record = self._refresh_tokens.get(token)
            if record is None:
                raise _invalid_grant()
            grant = record.grant
            if (
                grant.client_id != client.client_id
                or grant.revoked
                or grant.expires_at <= now
            ):
                raise _invalid_grant()
            if self._policy.rotate_refresh_tokens and (
                record.used_at is not None
                and now - record.used_at >= self._policy.refresh_grace
            ):
                grant.revoked = True
                self._discard_grant(grant)
                raise _invalid_grant()
            requested = set(requested_scopes)
            if not requested.issubset(grant.scopes):
                raise OAuthError(
                    "invalid_scope", "The scope exceeds the original grant."
                )
            scopes = (
                tuple(scope for scope in grant.scopes if scope in requested)
                if requested
                else grant.scopes
            )
            if self._policy.rotate_refresh_tokens:
                if record.used_at is None:
                    record.used_at = now
                    self._rotate(grant, now)
            else:
                # Keep the original refresh-token deadline, while issuing a new
                # access token for SDKs that refresh before it expires.
                grant.access_token = ""
            return self._refresh_result(grant, now, scopes)

    def _refresh_result(
        self, grant: _RefreshGrant, now: float, scopes: tuple[str, ...]
    ) -> TokenSet:
        # Keep one refresh chain. Reuse an active access token only if its scope matches.
        access = self._tokens.get(grant.access_token)
        if access is None or access.expires_at <= now or access.scopes != scopes:
            grant.access_token = self._issue(
                grant.client_id,
                now,
                scopes,
                grant,
                subject=grant.subject,
                user_authenticated=grant.user_authenticated,
            )
            access = self._tokens[grant.access_token]
        return TokenSet(
            grant.access_token,
            ceil(access.expires_at - now),
            access.scopes,
            grant.refresh_token,
        )

    def revoke(self, handle: AuthenticatedClient, token: str) -> None:
        """Revoke the client's token and its associated refresh grant, if any."""
        client = self._require_client(handle)
        if not token:
            raise OAuthError("invalid_request", "token is required.")
        with self._lock:
            now = self._clock()
            self._cleanup_expired_grants(now)
            access = self._tokens.get(token)
            if access is not None:
                grant = access.grant
                if access.client_id == client.client_id:
                    del self._tokens[token]
            elif (refresh := self._refresh_tokens.get(token)) is not None:
                grant = refresh.grant
            else:
                grant = self._access_grants.get(token)
            if (
                grant is not None
                and grant.client_id == client.client_id
                and (
                    grant.expires_at > now
                    or (access is not None and access.expires_at > now)
                )
            ):
                grant.revoked = True
                self._discard_grant(grant)

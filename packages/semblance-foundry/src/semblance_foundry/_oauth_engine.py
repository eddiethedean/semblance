"""In-memory OAuth grants and token lifecycle, independent of HTTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from math import ceil
from threading import Lock
from time import monotonic

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


@dataclass(frozen=True)
class OAuthPolicy:
    access_token_ttl: int
    code_ttl: int
    refresh_idle_ttl: int
    refresh_grace: int


@dataclass(frozen=True)
class ClientRegistration:
    client_id: str
    client_secret: str | None = field(default=None, repr=False)
    redirect_uris: tuple[str, ...] = ()
    scopes: tuple[str, ...] | None = None


@dataclass(frozen=True)
class AuthorizationRequest:
    client: ClientRegistration
    redirect_uri: str
    redirect_required: bool
    challenge: str


@dataclass(frozen=True)
class TokenSet:
    access_token: str = field(repr=False)
    expires_in: int
    scopes: tuple[str, ...]
    refresh_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _AuthorizationCode:
    request: AuthorizationRequest
    scopes: tuple[str, ...]
    allow_refresh: bool
    expires_at: float


@dataclass
class _RefreshGrant:
    client_id: str
    scopes: tuple[str, ...]
    expires_at: float = 0
    refresh_token: str = ""
    access_token: str = ""
    revoked: bool = False


@dataclass
class _RefreshToken:
    grant: _RefreshGrant
    used_at: float | None = None


@dataclass(frozen=True)
class _AccessToken:
    client_id: str
    expires_at: float
    grant: _RefreshGrant | None
    scopes: tuple[str, ...]


class OAuthError(Exception):
    def __init__(self, error: str, description: str) -> None:
        self.error = error
        self.description = description
        super().__init__(error)


def _invalid_grant() -> OAuthError:
    return OAuthError("invalid_grant", "The grant is invalid or expired.")


class OAuthEngine:
    """Manage registrations and token state belonging to one mock."""

    def __init__(
        self,
        clients: tuple[ClientRegistration, ...],
        policy: OAuthPolicy,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._clients = {client.client_id: client for client in clients}
        self._policy = policy
        self._clock = clock
        self._codes: dict[str, _AuthorizationCode] = {}
        self._tokens: dict[str, _AccessToken] = {}
        # Keep access token handles for revocation after bearer validation expires.
        self._access_grants: dict[str, _RefreshGrant] = {}
        self._refresh_tokens: dict[str, _RefreshToken] = {}
        self._lock = Lock()

    def authenticate(self, client_id: str, secret: str | None) -> ClientRegistration:
        client = self._clients.get(client_id)
        if client is not None:
            registered_secret = client.client_secret
            if registered_secret is None:
                if secret is None:
                    return client
            elif secret is not None and hmac.compare_digest(
                secret.encode("utf-8"), registered_secret.encode("utf-8")
            ):
                return client
        raise OAuthError("invalid_client", "Invalid client credentials.")

    @staticmethod
    def validate_scopes(client: ClientRegistration, scopes: tuple[str, ...]) -> None:
        if client.scopes is not None and not set(scopes).issubset(client.scopes):
            raise OAuthError("invalid_scope", "The client cannot request those scopes.")

    def prepare_authorization(
        self,
        *,
        client_id: str,
        redirect_uri: str | None,
        response_type: str | None,
        challenge: str,
        challenge_method: str | None,
    ) -> AuthorizationRequest:
        client = self._clients.get(client_id)
        if client is None or not client.redirect_uris:
            raise OAuthError("unauthorized_client", "Unknown or unauthorized client.")
        redirect_required = redirect_uri is not None
        if redirect_uri is None:
            redirect_uri = client.redirect_uris[0]
        if redirect_uri not in client.redirect_uris:
            raise OAuthError("invalid_request", "The redirect URI is not registered.")
        if response_type != "code":
            raise OAuthError("unsupported_response_type", "Use response_type=code.")
        if challenge_method != "S256" or not _CHALLENGE.fullmatch(challenge):
            raise OAuthError(
                "invalid_request", "A valid S256 PKCE challenge is required."
            )
        return AuthorizationRequest(client, redirect_uri, redirect_required, challenge)

    def issue_code(
        self,
        request: AuthorizationRequest,
        scopes: tuple[str, ...],
        *,
        allow_refresh: bool,
    ) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            while self._codes:
                oldest = next(iter(self._codes))
                if self._codes[oldest].expires_at > now:
                    break
                del self._codes[oldest]
            self._codes[code] = _AuthorizationCode(
                request, scopes, allow_refresh, now + self._policy.code_ttl
            )
        return code

    def exchange_code(
        self,
        client: ClientRegistration,
        *,
        code: str,
        verifier: str,
        redirect_uri: str | None,
        scopes: tuple[str, ...] | None,
    ) -> TokenSet:
        if not code or not verifier:
            raise OAuthError("invalid_request", "code and code_verifier are required.")
        with self._lock:
            now = self._clock()
            pending = self._codes.get(code)
            if pending is None or pending.expires_at <= now:
                raise _invalid_grant()
            request = pending.request
            if request.client.client_id != client.client_id:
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
            if scopes is not None and set(scopes) != set(pending.scopes):
                raise OAuthError(
                    "invalid_scope", "The scope must match the original grant."
                )
            del self._codes[code]

            if pending.allow_refresh:
                grant = _RefreshGrant(client.client_id, pending.scopes)
                self._rotate(grant, now)
                return self._refresh_result(grant, now, pending.scopes)
            token = self._issue(client.client_id, now, pending.scopes)
            return TokenSet(token, self._policy.access_token_ttl, pending.scopes)

    def issue_client_credentials(
        self, client: ClientRegistration, scopes: tuple[str, ...]
    ) -> TokenSet:
        if client.client_secret is None:
            raise OAuthError(
                "unauthorized_client", "This grant requires a confidential client."
            )
        self.validate_scopes(client, scopes)
        with self._lock:
            token = self._issue(client.client_id, self._clock(), scopes)
            return TokenSet(token, self._policy.access_token_ttl, scopes)

    def accepts(self, token: str) -> bool:
        with self._lock:
            access = self._tokens.get(token)
            if access is not None and not self._access_active(access, self._clock()):
                del self._tokens[token]
                return False
            return access is not None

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
    ) -> str:
        # All access tokens have the same lifetime, in insertion order.
        while self._tokens:
            oldest = next(iter(self._tokens))
            if self._access_active(self._tokens[oldest], now):
                break
            del self._tokens[oldest]
        token = secrets.token_urlsafe(32)
        self._tokens[token] = _AccessToken(
            client_id, now + self._policy.access_token_ttl, grant, scopes
        )
        if grant is not None:
            self._access_grants[token] = grant
        return token

    def _rotate(self, grant: _RefreshGrant, now: float) -> None:
        self._refresh_tokens = {
            value: record
            for value, record in self._refresh_tokens.items()
            if not record.grant.revoked and record.grant.expires_at > now
        }
        self._access_grants = {
            value: linked
            for value, linked in self._access_grants.items()
            if not linked.revoked and linked.expires_at > now
        }
        grant.refresh_token = secrets.token_urlsafe(32)
        grant.access_token = ""
        grant.expires_at = now + self._policy.refresh_idle_ttl
        self._refresh_tokens[grant.refresh_token] = _RefreshToken(grant)

    def refresh(
        self,
        client: ClientRegistration,
        token: str,
        requested_scopes: tuple[str, ...] = (),
    ) -> TokenSet:
        if not token:
            raise OAuthError("invalid_request", "refresh_token is required.")
        with self._lock:
            now = self._clock()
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
            if (
                record.used_at is not None
                and now - record.used_at >= self._policy.refresh_grace
            ):
                grant.revoked = True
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
            if record.used_at is None:
                record.used_at = now
                self._rotate(grant, now)
            return self._refresh_result(grant, now, scopes)

    def _refresh_result(
        self, grant: _RefreshGrant, now: float, scopes: tuple[str, ...]
    ) -> TokenSet:
        # Keep one refresh chain. Reuse an active access token only if its scope matches.
        access = self._tokens.get(grant.access_token)
        if access is None or access.expires_at <= now or access.scopes != scopes:
            grant.access_token = self._issue(grant.client_id, now, scopes, grant)
            access = self._tokens[grant.access_token]
        return TokenSet(
            grant.access_token,
            ceil(access.expires_at - now),
            access.scopes,
            grant.refresh_token,
        )

    def revoke(self, client: ClientRegistration, token: str) -> None:
        if not token:
            raise OAuthError("invalid_request", "token is required.")
        with self._lock:
            now = self._clock()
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

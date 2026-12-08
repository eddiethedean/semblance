"""Multipass OAuth grants and token lifecycle for local Foundry simulations."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from html import escape
from math import ceil
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from semblance_foundry.config import OAuthClientCredentials, OAuthPublicClient

AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
TOKEN_PATH = "/multipass/api/oauth2/token"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_CODE_TTL = 10 * 60
_REFRESH_IDLE_TTL = 30 * 24 * 60 * 60
_REFRESH_GRACE = 60
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_Client = OAuthClientCredentials | OAuthPublicClient


@dataclass(frozen=True)
class _AuthorizationCode:
    client_id: str
    redirect_uri: str
    redirect_required: bool
    challenge: str
    scopes: tuple[str, ...]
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


class _OAuthError(Exception):
    def __init__(self, error: str, description: str, *, basic: bool = False) -> None:
        self.error = error
        self.description = description
        self.basic = basic
        super().__init__(error)

    def response(self) -> JSONResponse:
        headers = dict(_NO_CACHE)
        if self.basic:
            headers["WWW-Authenticate"] = 'Basic realm="semblance-foundry"'
        return JSONResponse(
            {"error": self.error, "error_description": self.description},
            status_code=401 if self.basic else 400,
            headers=headers,
        )


def _invalid_client(*, basic: bool = False) -> _OAuthError:
    return _OAuthError("invalid_client", "Invalid client credentials.", basic=basic)


def _invalid_grant() -> _OAuthError:
    return _OAuthError("invalid_grant", "The grant is invalid or expired.")


def _unique_parameters(pairs: list[tuple[str, str]]) -> dict[str, str]:
    params = dict(pairs)
    if len(params) != len(pairs):
        raise _OAuthError("invalid_request", "Request parameters must be unique.")
    return params


async def _read_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").partition(";")[0]
    if content_type.strip().lower() != "application/x-www-form-urlencoded":
        raise _OAuthError("invalid_request", "Expected a URL encoded form.")
    try:
        pairs = parse_qsl(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
            errors="strict",
        )
    except ValueError:
        raise _OAuthError("invalid_request", "Malformed form body.") from None
    return _unique_parameters(pairs)


def _client_credentials(
    request: Request, form: dict[str, str]
) -> tuple[str, str, bool]:
    headers = request.headers.getlist("authorization")
    if not headers:
        return form.get("client_id", ""), form.get("client_secret", ""), False
    if len(headers) != 1 or "client_id" in form or "client_secret" in form:
        raise _OAuthError("invalid_request", "Use one client authentication method.")

    parts = headers[0].split()
    if len(parts) != 2 or parts[0].lower() != "basic":
        raise _invalid_client(basic=True)
    try:
        decoded = base64.b64decode(parts[1], validate=True).decode("utf-8")
        client_id, separator, client_secret = decoded.partition(":")
        if not separator:
            raise ValueError("missing separator")
        return (
            unquote_plus(client_id, errors="strict"),
            unquote_plus(client_secret, errors="strict"),
            True,
        )
    except ValueError:
        raise _invalid_client(basic=True) from None


def _scopes(client: _Client, requested: str, *, offline: bool) -> tuple[str, ...]:
    scopes = tuple(dict.fromkeys(requested.split() or client.scopes or ()))
    api_scopes = tuple(scope for scope in scopes if scope != "offline_access")
    if client.scopes is not None and not set(api_scopes).issubset(client.scopes):
        raise _OAuthError("invalid_scope", "The client cannot request those scopes.")
    if offline and "offline_access" in requested.split():
        return (*api_scopes, "offline_access")
    return api_scopes


def _validate_code_scope(requested: str | None, scopes: tuple[str, ...]) -> None:
    # SDKs may repeat the authorized scopes when exchanging the code.
    if requested and set(requested.split()) != set(scopes):
        raise _OAuthError("invalid_scope", "The scope must match the original grant.")


def _redirect(uri: str, state: str | None, **parameters: str) -> RedirectResponse:
    if state is not None:
        parameters["state"] = state
    parts = urlsplit(uri)
    query = "&".join(filter(None, (parts.query, urlencode(parameters))))
    return RedirectResponse(
        urlunsplit(parts._replace(query=query)), status_code=302, headers=_NO_CACHE
    )


class OAuthTokenIssuer:
    """OAuth registrations, codes, and tokens owned by one Foundry mock."""

    def __init__(
        self, clients: tuple[_Client, ...], ttl: int, *, auto_approve: bool
    ) -> None:
        self._clients = {client.client_id: client for client in clients}
        self._ttl = ttl
        self._auto_approve = auto_approve
        self._codes: dict[str, _AuthorizationCode] = {}
        self._tokens: dict[str, _AccessToken] = {}
        # Keep access token handles for revocation after bearer validation expires.
        self._access_grants: dict[str, _RefreshGrant] = {}
        self._refresh_tokens: dict[str, _RefreshToken] = {}
        self._lock = Lock()

    def handles(self, request: Request) -> bool:
        """Whether an enabled OAuth route handles its own authentication."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        if request.method == "GET":
            return path in (AUTHORIZE_PATH, root + AUTHORIZE_PATH)
        return request.method == "POST" and path in (
            TOKEN_PATH,
            root + TOKEN_PATH,
            REVOKE_PATH,
            root + REVOKE_PATH,
        )

    def accepts(self, token: str) -> bool:
        with self._lock:
            access = self._tokens.get(token)
            if access is not None and not self._access_active(access, monotonic()):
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
        self._tokens[token] = _AccessToken(client_id, now + self._ttl, grant, scopes)
        if grant is not None:
            self._access_grants[token] = grant
        return token

    def _authenticate(self, request: Request, form: dict[str, str]) -> _Client:
        client_id, secret, basic = _client_credentials(request, form)
        client = self._clients.get(client_id)
        if client is None:
            raise _invalid_client(basic=basic)
        if isinstance(client, OAuthPublicClient):
            if basic or "client_secret" in form:
                raise _invalid_client(basic=basic)
        elif not hmac.compare_digest(
            secret.encode("utf-8"), client.client_secret.encode("utf-8")
        ):
            raise _invalid_client(basic=basic)
        return client

    def _authorize(self, request: Request) -> Response:
        params = _unique_parameters(request.query_params.multi_items())
        client = self._clients.get(params.get("client_id", ""))
        if client is None or not client.redirect_uris:
            raise _OAuthError("unauthorized_client", "Unknown or unauthorized client.")
        redirect_uri = params.get("redirect_uri", client.redirect_uris[0])
        if redirect_uri not in client.redirect_uris:
            raise _OAuthError("invalid_request", "The redirect URI is not registered.")
        if params.get("response_type") != "code":
            raise _OAuthError("unsupported_response_type", "Use response_type=code.")
        challenge = params.get("code_challenge", "")
        if params.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(
            challenge
        ):
            raise _OAuthError(
                "invalid_request", "A valid S256 PKCE challenge is required."
            )
        scopes = _scopes(client, params.get("scope", ""), offline=True)
        state = params.get("state")
        if not self._auto_approve:
            return _redirect(redirect_uri, state, error="access_denied")

        code = secrets.token_urlsafe(32)
        with self._lock:
            now = monotonic()
            while self._codes:
                oldest = next(iter(self._codes))
                if self._codes[oldest].expires_at > now:
                    break
                del self._codes[oldest]
            self._codes[code] = _AuthorizationCode(
                client.client_id,
                redirect_uri,
                "redirect_uri" in params,
                challenge,
                scopes,
                now + _CODE_TTL,
            )
        return _redirect(redirect_uri, state, code=code)

    def _exchange_code(
        self, client: _Client, form: dict[str, str], now: float
    ) -> JSONResponse:
        code = form.get("code", "")
        verifier = form.get("code_verifier", "")
        if not code or not verifier:
            raise _OAuthError("invalid_request", "code and code_verifier are required.")
        pending = self._codes.get(code)
        if (
            pending is None
            or pending.expires_at <= now
            or pending.client_id != client.client_id
        ):
            raise _invalid_grant()
        redirect_uri = form.get("redirect_uri")
        if (
            pending.redirect_required or redirect_uri is not None
        ) and redirect_uri != pending.redirect_uri:
            raise _invalid_grant()
        if not _VERIFIER.fullmatch(verifier):
            raise _invalid_grant()
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        )
        if not hmac.compare_digest(
            challenge.rstrip(b"="), pending.challenge.encode("ascii")
        ):
            raise _invalid_grant()
        _validate_code_scope(form.get("scope"), pending.scopes)
        del self._codes[code]

        if "offline_access" in pending.scopes:
            grant = _RefreshGrant(client.client_id, pending.scopes)
            self._rotate(grant, now)
            return self._refresh_response(grant, now, pending.scopes)
        token = self._issue(client.client_id, now, pending.scopes)
        return self._token_response(token, self._ttl, pending.scopes)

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
        grant.expires_at = now + _REFRESH_IDLE_TTL
        self._refresh_tokens[grant.refresh_token] = _RefreshToken(grant)

    def _refresh(
        self, client: _Client, form: dict[str, str], now: float
    ) -> JSONResponse:
        token = form.get("refresh_token", "")
        if not token:
            raise _OAuthError("invalid_request", "refresh_token is required.")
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
        if record.used_at is not None and now - record.used_at >= _REFRESH_GRACE:
            grant.revoked = True
            raise _invalid_grant()
        requested = set(form.get("scope", "").split())
        if not requested.issubset(grant.scopes):
            raise _OAuthError("invalid_scope", "The scope exceeds the original grant.")
        scopes = (
            tuple(scope for scope in grant.scopes if scope in requested)
            if requested
            else grant.scopes
        )
        if record.used_at is None:
            record.used_at = now
            self._rotate(grant, now)
        return self._refresh_response(grant, now, scopes)

    def _refresh_response(
        self, grant: _RefreshGrant, now: float, scopes: tuple[str, ...]
    ) -> JSONResponse:
        # Keep one refresh chain. A retry can reuse an active access token only
        # when it matches the requested scope.
        access = self._tokens.get(grant.access_token)
        if access is None or access.expires_at <= now or access.scopes != scopes:
            grant.access_token = self._issue(grant.client_id, now, scopes, grant)
            access = self._tokens[grant.access_token]
        return self._token_response(
            grant.access_token,
            ceil(access.expires_at - now),
            access.scopes,
            refresh_token=grant.refresh_token,
        )

    @staticmethod
    def _token_response(
        token: str,
        expires_in: int,
        scopes: tuple[str, ...],
        *,
        refresh_token: str | None = None,
        include_empty_scope: bool = False,
    ) -> JSONResponse:
        body: dict[str, str | int] = {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": expires_in,
        }
        if scopes or include_empty_scope:
            body["scope"] = " ".join(scopes)
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        return JSONResponse(body, headers=_NO_CACHE)

    def _grant(self, request: Request, form: dict[str, str]) -> JSONResponse:
        grant_type = form.get("grant_type")
        if not grant_type:
            raise _OAuthError("invalid_request", "grant_type is required.")
        if grant_type not in (
            "client_credentials",
            "authorization_code",
            "refresh_token",
        ):
            raise _OAuthError(
                "unsupported_grant_type", "The requested grant is unsupported."
            )
        client = self._authenticate(request, form)
        with self._lock:
            now = monotonic()
            if grant_type == "authorization_code":
                return self._exchange_code(client, form, now)
            if grant_type == "refresh_token":
                return self._refresh(client, form, now)
            if isinstance(client, OAuthPublicClient):
                raise _OAuthError(
                    "unauthorized_client", "This grant requires a confidential client."
                )
            requested = form.get("scope", "")
            # The Python SDK adds offline_access even for client credentials.
            scopes = _scopes(client, requested, offline=False)
            token = self._issue(client.client_id, now, scopes)
            return self._token_response(
                token, self._ttl, scopes, include_empty_scope=bool(requested.split())
            )

    def _revoke(self, request: Request, form: dict[str, str]) -> Response:
        client = self._authenticate(request, form)
        token = form.get("token")
        if not token:
            raise _OAuthError("invalid_request", "token is required.")
        with self._lock:
            now = monotonic()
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
        return Response(status_code=200, headers=_NO_CACHE)

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get(AUTHORIZE_PATH)
        async def authorize(request: Request) -> Response:
            try:
                return self._authorize(request)
            except _OAuthError as exc:
                return HTMLResponse(
                    f"<h1>{escape(exc.error)}</h1><p>{escape(exc.description)}</p>",
                    status_code=400,
                    headers=_NO_CACHE,
                )

        @router.post(TOKEN_PATH)
        async def issue_token(request: Request) -> JSONResponse:
            try:
                return self._grant(request, await _read_form(request))
            except _OAuthError as exc:
                return exc.response()

        @router.post(REVOKE_PATH)
        async def revoke(request: Request) -> Response:
            try:
                return self._revoke(request, await _read_form(request))
            except _OAuthError as exc:
                return exc.response()

        return router

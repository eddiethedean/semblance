"""Foundry's HTTP interface and policies for the OAuth engine."""

from __future__ import annotations

import base64
from html import escape
from time import monotonic
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from semblance_foundry._oauth_engine import (
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
    TokenSet,
)
from semblance_foundry.config import OAuthClientCredentials, OAuthPublicClient

AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
TOKEN_PATH = "/multipass/api/oauth2/token"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_CODE_TTL = 10 * 60
_REFRESH_IDLE_TTL = 30 * 24 * 60 * 60
_REFRESH_GRACE = 60


def _error_response(request: Request, exc: OAuthError) -> JSONResponse:
    challenge_basic = (
        exc.error == "invalid_client" and "authorization" in request.headers
    )
    headers = dict(_NO_CACHE)
    if challenge_basic:
        headers["WWW-Authenticate"] = 'Basic realm="semblance-foundry"'
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description},
        status_code=401 if challenge_basic else 400,
        headers=headers,
    )


def _unique_parameters(pairs: list[tuple[str, str]]) -> dict[str, str]:
    params = dict(pairs)
    if len(params) != len(pairs):
        raise OAuthError("invalid_request", "Request parameters must be unique.")
    return params


async def _read_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").partition(";")[0]
    if content_type.strip().lower() != "application/x-www-form-urlencoded":
        raise OAuthError("invalid_request", "Expected a URL encoded form.")
    try:
        pairs = parse_qsl(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
            errors="strict",
        )
    except ValueError:
        raise OAuthError("invalid_request", "Malformed form body.") from None
    return _unique_parameters(pairs)


def _client_credentials(
    request: Request, form: dict[str, str]
) -> tuple[str, str | None]:
    headers = request.headers.getlist("authorization")
    if not headers:
        return form.get("client_id", ""), form.get("client_secret")
    if len(headers) != 1 or "client_id" in form or "client_secret" in form:
        raise OAuthError("invalid_request", "Use one client authentication method.")

    parts = headers[0].split()
    if len(parts) != 2 or parts[0].lower() != "basic":
        raise OAuthError("invalid_client", "Invalid client credentials.")
    try:
        decoded = base64.b64decode(parts[1], validate=True).decode("utf-8")
        client_id, separator, client_secret = decoded.partition(":")
        if not separator:
            raise ValueError("missing separator")
        return (
            unquote_plus(client_id, errors="strict"),
            unquote_plus(client_secret, errors="strict"),
        )
    except ValueError:
        raise OAuthError("invalid_client", "Invalid client credentials.") from None


def _api_scopes(client: ClientRegistration, requested: list[str]) -> tuple[str, ...]:
    scopes = dict.fromkeys(requested or client.scopes or ())
    return tuple(scope for scope in scopes if scope != "offline_access")


def _redirect(uri: str, state: str | None, **parameters: str) -> RedirectResponse:
    if state is not None:
        parameters["state"] = state
    parts = urlsplit(uri)
    query = "&".join(filter(None, (parts.query, urlencode(parameters))))
    return RedirectResponse(
        urlunsplit(parts._replace(query=query)), status_code=302, headers=_NO_CACHE
    )


def _token_response(
    tokens: TokenSet, *, include_empty_scope: bool = False
) -> JSONResponse:
    body: dict[str, str | int] = {
        "access_token": tokens.access_token,
        "token_type": "Bearer",
        "expires_in": tokens.expires_in,
    }
    if tokens.scopes or include_empty_scope:
        body["scope"] = " ".join(tokens.scopes)
    if tokens.refresh_token is not None:
        body["refresh_token"] = tokens.refresh_token
    return JSONResponse(body, headers=_NO_CACHE)


class OAuthTokenIssuer:
    """Present one mock's OAuth engine through the Foundry interface."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials | OAuthPublicClient, ...],
        ttl: int,
        *,
        auto_approve: bool,
    ) -> None:
        registrations = tuple(
            ClientRegistration(
                client_id=client.client_id,
                client_secret=(
                    client.client_secret
                    if isinstance(client, OAuthClientCredentials)
                    else None
                ),
                redirect_uris=client.redirect_uris,
                scopes=client.scopes,
            )
            for client in clients
        )
        policy = OAuthPolicy(
            access_token_ttl=ttl,
            code_ttl=_CODE_TTL,
            refresh_idle_ttl=_REFRESH_IDLE_TTL,
            refresh_grace=_REFRESH_GRACE,
        )
        self._engine = OAuthEngine(registrations, policy, clock=lambda: monotonic())
        self._auto_approve = auto_approve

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
        return self._engine.accepts(token)

    def _authorize(self, request: Request) -> Response:
        params = _unique_parameters(request.query_params.multi_items())
        authorization = self._engine.prepare_authorization(
            client_id=params.get("client_id", ""),
            redirect_uri=params.get("redirect_uri"),
            response_type=params.get("response_type"),
            challenge=params.get("code_challenge", ""),
            challenge_method=params.get("code_challenge_method"),
        )
        requested = params.get("scope", "").split()
        scopes = _api_scopes(authorization.client, requested)
        self._engine.validate_scopes(authorization.client, scopes)
        allow_refresh = "offline_access" in requested
        if allow_refresh:
            scopes = (*scopes, "offline_access")
        state = params.get("state")
        if not self._auto_approve:
            return _redirect(authorization.redirect_uri, state, error="access_denied")

        code = self._engine.issue_code(
            authorization, scopes, allow_refresh=allow_refresh
        )
        return _redirect(authorization.redirect_uri, state, code=code)

    def _grant(self, request: Request, form: dict[str, str]) -> JSONResponse:
        grant_type = form.get("grant_type")
        if not grant_type:
            raise OAuthError("invalid_request", "grant_type is required.")
        if grant_type not in (
            "client_credentials",
            "authorization_code",
            "refresh_token",
        ):
            raise OAuthError(
                "unsupported_grant_type", "The requested grant is unsupported."
            )

        client = self._engine.authenticate(*_client_credentials(request, form))
        scope = form.get("scope", "")
        requested = scope.split()
        if grant_type == "authorization_code":
            tokens = self._engine.exchange_code(
                client,
                code=form.get("code", ""),
                verifier=form.get("code_verifier", ""),
                redirect_uri=form.get("redirect_uri"),
                scopes=tuple(requested) if scope else None,
            )
            return _token_response(tokens)
        if grant_type == "refresh_token":
            tokens = self._engine.refresh(
                client, form.get("refresh_token", ""), tuple(requested)
            )
            return _token_response(tokens)

        # The Python SDK adds offline_access even for client credentials.
        tokens = self._engine.issue_client_credentials(
            client, _api_scopes(client, requested)
        )
        return _token_response(tokens, include_empty_scope=bool(requested))

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get(AUTHORIZE_PATH)
        async def authorize(request: Request) -> Response:
            try:
                return self._authorize(request)
            except OAuthError as exc:
                return HTMLResponse(
                    f"<h1>{escape(exc.error)}</h1><p>{escape(exc.description)}</p>",
                    status_code=400,
                    headers=_NO_CACHE,
                )

        @router.post(TOKEN_PATH)
        async def issue_token(request: Request) -> JSONResponse:
            try:
                return self._grant(request, await _read_form(request))
            except OAuthError as exc:
                return _error_response(request, exc)

        @router.post(REVOKE_PATH)
        async def revoke(request: Request) -> Response:
            try:
                form = await _read_form(request)
                client = self._engine.authenticate(*_client_credentials(request, form))
                self._engine.revoke(client, form.get("token", ""))
            except OAuthError as exc:
                return _error_response(request, exc)
            return Response(status_code=200, headers=_NO_CACHE)

        return router

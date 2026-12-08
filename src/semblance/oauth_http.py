"""FastAPI integration for Semblance OAuth simulations."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from semblance.oauth import OAuthEngine, OAuthError, TokenSet

__all__ = ["OAuthPaths", "create_oauth_router"]

_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


@dataclass(frozen=True)
class OAuthPaths:
    """Distinct, literal HTTP paths for one OAuth router."""

    authorize: str = "/oauth/authorize"
    token: str = "/oauth/token"
    revoke: str = "/oauth/revoke"

    def __post_init__(self) -> None:
        paths = (self.authorize, self.token, self.revoke)
        if len(set(paths)) != len(paths) or any(
            not path.startswith("/")
            or path.startswith("//")
            or any(char in "{}?#" or char.isspace() for char in path)
            for path in paths
        ):
            raise ValueError("OAuth paths must be distinct literal HTTP paths")


def _error_response(request: Request, exc: OAuthError, realm: str) -> JSONResponse:
    challenge_basic = (
        exc.error == "invalid_client" and "authorization" in request.headers
    )
    headers = dict(_NO_CACHE)
    if challenge_basic:
        headers["WWW-Authenticate"] = f'Basic realm="{realm}"'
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


def create_oauth_router(
    engine: OAuthEngine,
    *,
    paths: OAuthPaths = OAuthPaths(),
    auto_approve: bool = True,
    realm: str = "semblance",
    authorization_error: Callable[[OAuthError], Response] | None = None,
) -> APIRouter:
    """Expose a local engine through configurable OAuth endpoints.

    This router simulates consent. An application can override the presentation
    of authorization errors while using the normal OAuth JSON token endpoints.
    """
    if any(not (" " <= char <= "~") or char in '"\\' for char in realm):
        raise ValueError(
            "OAuth Basic realm must contain printable ASCII without quotes or backslashes"
        )
    router = APIRouter()

    @router.get(paths.authorize)
    async def authorize(request: Request) -> Response:
        try:
            params = _unique_parameters(request.query_params.multi_items())
            requested = tuple(params.get("scope", "").split())
            refresh_scope = engine.refresh_scope
            authorization = engine.prepare_authorization(
                client_id=params.get("client_id", ""),
                redirect_uri=params.get("redirect_uri"),
                response_type=params.get("response_type"),
                challenge=params.get("code_challenge", ""),
                challenge_method=params.get("code_challenge_method"),
                requested_scopes=requested,
                allow_refresh=refresh_scope is not None and refresh_scope in requested,
            )
            state = params.get("state")
            if not auto_approve:
                return _redirect(
                    authorization.redirect_uri, state, error="access_denied"
                )
            return _redirect(
                authorization.redirect_uri, state, code=engine.issue_code(authorization)
            )
        except OAuthError as exc:
            if authorization_error is not None:
                return authorization_error(exc)
            return _error_response(request, exc, realm)

    @router.post(paths.token)
    async def issue_token(request: Request) -> JSONResponse:
        try:
            form = await _read_form(request)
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

            client = engine.authenticate(*_client_credentials(request, form))
            scope = form.get("scope", "")
            requested = tuple(scope.split())
            if grant_type == "authorization_code":
                tokens = engine.exchange_code(
                    client,
                    code=form.get("code", ""),
                    verifier=form.get("code_verifier", ""),
                    redirect_uri=form.get("redirect_uri"),
                    scopes=requested if scope else None,
                )
                return _token_response(tokens)
            if grant_type == "refresh_token":
                tokens = engine.refresh(
                    client, form.get("refresh_token", ""), requested
                )
                return _token_response(tokens)

            tokens = engine.issue_client_credentials(client, requested)
            return _token_response(tokens, include_empty_scope=bool(requested))
        except OAuthError as exc:
            return _error_response(request, exc, realm)

    @router.post(paths.revoke)
    async def revoke(request: Request) -> Response:
        try:
            form = await _read_form(request)
            client = engine.authenticate(*_client_credentials(request, form))
            engine.revoke(client, form.get("token", ""))
        except OAuthError as exc:
            return _error_response(request, exc, realm)
        return Response(status_code=200, headers=_NO_CACHE)

    return router

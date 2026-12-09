"""FastAPI integration for Semblance OAuth simulations."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from semblance.oauth import (
    OAuthClientAuthenticationMethod,
    OAuthEngine,
    OAuthError,
    OAuthGrantType,
    TokenSet,
)

__all__ = ["OAuthPaths", "create_client_credentials_router", "create_oauth_router"]

_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_GRANT_FIELDS = {
    "client_credentials": (),
    "authorization_code": ("code", "code_verifier"),
    "refresh_token": ("refresh_token",),
}


class _OAuthTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"]
    expires_in: int
    scope: str | None = None
    refresh_token: str | None = None


class _OAuthErrorResponse(BaseModel):
    error: str
    error_description: str


_GRANT_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": _OAuthErrorResponse, "description": "Invalid OAuth request."},
    401: {
        "model": _OAuthErrorResponse,
        "description": "Client authentication failed.",
        "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
    },
}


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


def _error_response(
    request: Request,
    exc: OAuthError,
    realm: str,
    *,
    basic_auth_supported: bool = False,
) -> JSONResponse:
    challenge_basic = (
        exc.error == "invalid_client"
        and "authorization" in request.headers
        and basic_auth_supported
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
    request: Request,
    form: dict[str, str],
    *,
    basic_auth_form_encoded: bool = True,
) -> tuple[str, str | None, OAuthClientAuthenticationMethod]:
    headers = request.headers.getlist("authorization")
    if not headers:
        method: OAuthClientAuthenticationMethod = (
            "client_secret_post" if "client_secret" in form else "none"
        )
        return form.get("client_id", ""), form.get("client_secret"), method
    if len(headers) != 1 or "client_id" in form or "client_secret" in form:
        raise OAuthError("invalid_request", "Use one client authentication method.")

    parts = headers[0].split()
    if len(parts) != 2 or parts[0].lower() != "basic":
        raise OAuthError("invalid_client", "Invalid client credentials.")
    try:
        encoding = "utf-8" if basic_auth_form_encoded else "latin-1"
        decoded = base64.b64decode(parts[1], validate=True).decode(encoding)
        client_id, separator, client_secret = decoded.partition(":")
        if not separator:
            raise ValueError("missing separator")
        if not basic_auth_form_encoded:
            return client_id, client_secret, "client_secret_basic"
        return (
            unquote_plus(client_id, errors="strict"),
            unquote_plus(client_secret, errors="strict"),
            "client_secret_basic",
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


def _authorization_error_redirect(
    engine: OAuthEngine, request: Request, exc: OAuthError
) -> RedirectResponse | None:
    params = request.query_params
    # Duplicate callback or state information is ambiguous even if one value matches.
    client_ids = params.getlist("client_id")
    if len(client_ids) != 1 or any(
        len(params.getlist(name)) > 1 for name in ("redirect_uri", "state")
    ):
        return None
    try:
        uri = engine.authorization_redirect(
            client_id=client_ids[0], redirect_uri=params.get("redirect_uri")
        )
    except OAuthError:
        return None
    return _redirect(
        uri, params.get("state"), error=exc.error, error_description=exc.description
    )


def _authorize_openapi() -> dict[str, object]:
    fields = (
        ("response_type", True, "code"),
        ("client_id", True, None),
        ("redirect_uri", False, None),
        ("scope", False, None),
        ("state", False, None),
        ("code_challenge", True, None),
        ("code_challenge_method", True, "S256"),
    )
    return {
        "parameters": [
            {
                "name": name,
                "in": "query",
                "required": required,
                "schema": {"type": "string", **({"enum": [value]} if value else {})},
            }
            for name, required, value in fields
        ]
    }


def _form_openapi(schema: dict[str, object]) -> dict[str, object]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/x-www-form-urlencoded": {"schema": schema}},
        }
    }


def _client_form_fields(
    methods: tuple[OAuthClientAuthenticationMethod, ...],
) -> dict[str, dict[str, str]]:
    fields: dict[str, dict[str, str]] = {}
    if "none" in methods or "client_secret_post" in methods:
        fields["client_id"] = {
            "type": "string",
            "description": "Client ID for form authentication or the none method.",
        }
    if "client_secret_post" in methods:
        fields["client_secret"] = {
            "type": "string",
            "format": "password",
            "description": "Secret for confidential clients using form authentication.",
        }
    return fields


def _authentication_description(
    methods: tuple[OAuthClientAuthenticationMethod, ...],
) -> str:
    labels = []
    if "client_secret_basic" in methods:
        labels.append("HTTP Basic")
    if "client_secret_post" in methods:
        labels.append("form credentials")
    if "none" in methods:
        labels.append("a client ID without a secret")
    if len(labels) == 1:
        return f"Authenticate using {labels[0]}."
    return f"Authenticate using {', '.join(labels[:-1])}, or {labels[-1]}."


def _token_openapi(
    grants: tuple[OAuthGrantType, ...],
    authentication_methods: tuple[OAuthClientAuthenticationMethod, ...],
) -> dict[str, object]:
    properties = {
        **_client_form_fields(authentication_methods),
        "grant_type": {"type": "string"},
        "scope": {"type": "string"},
    }
    if "authorization_code" in grants:
        properties.update(
            {
                name: {"type": "string"}
                for name in ("code", "code_verifier", "redirect_uri")
            }
        )
    if "refresh_token" in grants:
        properties["refresh_token"] = {"type": "string"}
    return _form_openapi(
        {
            "type": "object",
            "properties": properties,
            "required": ["grant_type"],
            "oneOf": [
                {
                    "properties": {"grant_type": {"const": grant}},
                    "required": ["grant_type", *_GRANT_FIELDS[grant]],
                }
                for grant in grants
            ],
        }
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


def _validate_realm(realm: str) -> None:
    if any(not (" " <= char <= "~") or char in '"\\' for char in realm):
        raise ValueError(
            "OAuth Basic realm must contain printable ASCII without quotes or backslashes"
        )


def create_oauth_router(
    engine: OAuthEngine,
    *,
    paths: OAuthPaths = OAuthPaths(),
    auto_approve: bool = True,
    realm: str = "semblance",
    authorization_error: Callable[[OAuthError], Response] | None = None,
    include_revoke: bool = True,
    include_authorize: bool = True,
    basic_auth_form_encoded: bool = True,
) -> APIRouter:
    """Expose a local engine through configurable OAuth endpoints.

    This router simulates consent. An application can override the presentation
    of authorization errors while using the normal OAuth JSON token endpoints.
    Set ``basic_auth_form_encoded=False`` for clients that send raw Latin-1
    credentials in HTTP Basic headers. This does not affect form authentication.
    """
    _validate_realm(realm)
    router = APIRouter()
    authorization_bad_request: dict[str, object] = {
        "description": "Authorization request could not be completed by redirect."
    }
    if authorization_error is None:
        authorization_bad_request["model"] = _OAuthErrorResponse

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
            redirect = _authorization_error_redirect(engine, request, exc)
            if redirect is not None:
                return redirect
            return _error_response(request, exc, realm)

    if include_authorize and "authorization_code" in engine.grant_types:
        router.add_api_route(
            paths.authorize,
            authorize,
            methods=["GET"],
            status_code=302,
            response_class=RedirectResponse,
            openapi_extra=_authorize_openapi(),
            responses={
                302: {
                    "description": "Redirect to the registered callback with a code or OAuth error.",
                    "headers": {
                        "Location": {"schema": {"type": "string", "format": "uri"}}
                    },
                },
                400: authorization_bad_request,
            },
        )

    _add_token_route(
        router,
        engine,
        paths.token,
        realm,
        engine.grant_types,
        engine.client_authentication_methods,
        basic_auth_form_encoded=basic_auth_form_encoded,
    )

    if include_revoke:
        _add_revoke_route(
            router,
            engine,
            paths.revoke,
            realm,
            engine.client_authentication_methods,
            basic_auth_form_encoded=basic_auth_form_encoded,
        )

    return router


def create_client_credentials_router(
    engine: OAuthEngine, *, path: str = OAuthPaths.token, realm: str = "semblance"
) -> APIRouter:
    """Expose only the client credentials grant at a token endpoint."""
    _validate_realm(realm)
    if "client_credentials" not in engine.grant_types:
        raise ValueError("OAuth issuer does not support the client-credentials grant")
    router = APIRouter()
    _add_token_route(
        router,
        engine,
        path,
        realm,
        ("client_credentials",),
        engine.client_authentication_methods,
    )
    return router


def _add_revoke_route(
    router: APIRouter,
    engine: OAuthEngine,
    path: str,
    realm: str,
    authentication_methods: tuple[OAuthClientAuthenticationMethod, ...],
    *,
    basic_auth_form_encoded: bool = True,
) -> None:
    @router.post(
        path,
        response_class=Response,
        responses={200: {"description": "Revocation accepted."}, **_GRANT_ERRORS},
        openapi_extra=_form_openapi(
            {
                "type": "object",
                "properties": {
                    **_client_form_fields(authentication_methods),
                    "token": {"type": "string"},
                    "token_type_hint": {"type": "string"},
                },
                "required": ["token"],
            }
        ),
        description=(
            "Revoke a token. " + _authentication_description(authentication_methods)
        ),
    )
    async def revoke(request: Request) -> Response:
        try:
            form = await _read_form(request)
            client_id, client_secret, method = _client_credentials(
                request, form, basic_auth_form_encoded=basic_auth_form_encoded
            )
            client = engine.authenticate(client_id, client_secret, method=method)
            engine.revoke(client, form.get("token", ""))
        except OAuthError as exc:
            return _error_response(
                request,
                exc,
                realm,
                basic_auth_supported=("client_secret_basic" in authentication_methods),
            )
        return Response(status_code=200, headers=_NO_CACHE)


def _add_token_route(
    router: APIRouter,
    engine: OAuthEngine,
    path: str,
    realm: str,
    grants: tuple[OAuthGrantType, ...],
    authentication_methods: tuple[OAuthClientAuthenticationMethod, ...],
    *,
    basic_auth_form_encoded: bool = True,
) -> None:
    @router.post(
        path,
        response_model=_OAuthTokenResponse,
        responses=_GRANT_ERRORS,
        openapi_extra=_token_openapi(grants, authentication_methods),
        description=_authentication_description(authentication_methods),
    )
    async def issue_token(request: Request) -> JSONResponse:
        try:
            form = await _read_form(request)
            grant_type = form.get("grant_type")
            if not grant_type:
                raise OAuthError("invalid_request", "grant_type is required.")
            if grant_type not in grants:
                raise OAuthError(
                    "unsupported_grant_type", "The requested grant is unsupported."
                )

            client_id, client_secret, method = _client_credentials(
                request, form, basic_auth_form_encoded=basic_auth_form_encoded
            )
            client = engine.authenticate(client_id, client_secret, method=method)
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
            return _error_response(
                request,
                exc,
                realm,
                basic_auth_supported=("client_secret_basic" in authentication_methods),
            )

"""FastAPI integration for Semblance OAuth simulations."""

from __future__ import annotations

import base64
import hmac
import secrets
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from html import escape as html_escape
from threading import Lock
from time import monotonic
from types import MappingProxyType
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import (
    parse_qsl,
    quote,
    unquote_plus,
    urlencode,
    urlsplit,
    urlunsplit,
)

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from semblance.oauth import (
    AuthorizationRequest,
    OAuthClientAuthenticationMethod,
    OAuthEngine,
    OAuthError,
    OAuthGrantType,
    TokenSet,
)

__all__ = [
    "OAuthDiscoveryConfig",
    "OAuthConsentRequest",
    "OAuthConsentStore",
    "OAuthPaths",
    "OAuthResponseFormatter",
    "create_client_credentials_router",
    "create_oauth_router",
]

_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_GRANT_FIELDS = {
    "client_credentials": (),
    "authorization_code": ("code", "code_verifier"),
    "refresh_token": ("refresh_token",),
}
_CONSENT_COOKIE_PREFIX = "semblance_oauth_consent_"
_CONSENT_TTL = 5 * 60
_MAX_PENDING_CONSENTS = 1024


class _OAuthTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"]
    expires_in: int
    scope: str | None = None
    refresh_token: str | None = None


class _OAuthErrorResponse(BaseModel):
    error: str
    error_description: str


_DEFAULT_TOKEN_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "access_token": {"type": "string"},
        "token_type": {"type": "string", "enum": ["Bearer"]},
        "expires_in": {"type": "integer"},
        "scope": {"type": "string"},
        "refresh_token": {"type": "string"},
    },
    "required": ["access_token", "token_type", "expires_in"],
}
_DEFAULT_ERROR_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "error_description": {"type": "string"},
    },
    "required": ["error", "error_description"],
}


PayloadT = TypeVar("PayloadT")


@dataclass(frozen=True)
class OAuthConsentRequest:
    """Safe, validated details for rendering an interactive consent page."""

    client_id: str
    scopes: tuple[str, ...]
    transaction_id: str
    action_url: str


@dataclass(frozen=True)
class _ConsentTransaction:
    authorization: AuthorizationRequest
    state: str | None
    expires_at: float
    cookie_digest: str = field(repr=False)


@dataclass
class OAuthConsentStore:
    """Pending browser consent shared by routers for one OAuth issuer."""

    _transactions: dict[str, _ConsentTransaction] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock)


@dataclass(frozen=True)
class OAuthResponseFormatter(Generic[PayloadT]):
    """Serialize an OAuth response body and describe it in OpenAPI."""

    serializer: Callable[[PayloadT], Mapping[str, object]]
    schema: Mapping[str, object]

    def __post_init__(self) -> None:
        if not callable(self.serializer):
            raise ValueError("OAuth response formatter serializer must be callable")
        if not isinstance(self.schema, Mapping) or not self.schema:
            raise ValueError(
                "OAuth response formatter schema must be a nonempty mapping"
            )


_DISCOVERY_FIELDS = frozenset(
    {
        "issuer",
        "authorization_endpoint",
        "token_endpoint",
        "revocation_endpoint",
        "revocation_endpoint_auth_methods_supported",
        "grant_types_supported",
        "token_endpoint_auth_methods_supported",
        "response_types_supported",
        "code_challenge_methods_supported",
        "scopes_supported",
    }
)


def _valid_literal_path(path: str) -> bool:
    return (
        isinstance(path, str)
        and path.startswith("/")
        and not path.startswith("//")
        and not any(char in "{}?#" or char.isspace() for char in path)
    )


@dataclass(frozen=True)
class OAuthDiscoveryConfig:
    """Opt-in OAuth metadata routes and provider-specific discovery fields."""

    paths: tuple[str, ...]
    issuer_path: str = "/"
    issuer_url: str | None = None
    endpoint_base_url: str | None = None
    authorization_endpoint_url: str | None = None
    additional_metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.paths, tuple)
            or not self.paths
            or any(not _valid_literal_path(path) for path in self.paths)
            or len(set(self.paths)) != len(self.paths)
        ):
            raise ValueError("OAuth discovery paths must be distinct literal paths")
        if not _valid_literal_path(self.issuer_path):
            raise ValueError("OAuth discovery issuer_path must be a literal path")
        for name, value in (
            ("issuer_url", self.issuer_url),
            ("endpoint_base_url", self.endpoint_base_url),
            ("authorization_endpoint_url", self.authorization_endpoint_url),
        ):
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(
                    f"OAuth discovery {name} must be an absolute HTTP(S) URL"
                )
            issuer = urlsplit(value)
            if (
                issuer.scheme not in ("http", "https")
                or not issuer.netloc
                or issuer.username is not None
                or issuer.password is not None
                or issuer.query
                or issuer.fragment
            ):
                raise ValueError(
                    f"OAuth discovery {name} must be an absolute HTTP(S) URL"
                )
        if not isinstance(self.additional_metadata, Mapping) or any(
            not isinstance(name, str) or not name for name in self.additional_metadata
        ):
            raise ValueError("OAuth additional discovery metadata must use string keys")
        conflicts = _DISCOVERY_FIELDS.intersection(self.additional_metadata)
        if conflicts:
            raise ValueError(
                "OAuth additional discovery metadata cannot replace generated fields: "
                + ", ".join(sorted(conflicts))
            )
        object.__setattr__(
            self,
            "additional_metadata",
            MappingProxyType(deepcopy(dict(self.additional_metadata))),
        )


def _default_token_body(tokens: TokenSet) -> Mapping[str, object]:
    body: dict[str, object] = {
        "access_token": tokens.access_token,
        "token_type": "Bearer",
        "expires_in": tokens.expires_in,
    }
    if tokens.scopes:
        body["scope"] = " ".join(tokens.scopes)
    if tokens.refresh_token is not None:
        body["refresh_token"] = tokens.refresh_token
    return body


def _default_error_body(error: OAuthError) -> Mapping[str, object]:
    return {"error": error.error, "error_description": error.description}


_DEFAULT_TOKEN_FORMATTER = OAuthResponseFormatter(
    _default_token_body, _DEFAULT_TOKEN_SCHEMA
)
_DEFAULT_ERROR_FORMATTER = OAuthResponseFormatter(
    _default_error_body, _DEFAULT_ERROR_SCHEMA
)


def _response_documentation(
    description: str, schema: Mapping[str, object]
) -> dict[str, Any]:
    return {
        "description": description,
        "content": {"application/json": {"schema": dict(schema)}},
    }


def _error_responses(
    formatter: OAuthResponseFormatter[OAuthError],
) -> dict[int | str, dict[str, Any]]:
    if formatter is _DEFAULT_ERROR_FORMATTER:
        bad_request: dict[str, Any] = {
            "model": _OAuthErrorResponse,
            "description": "Invalid OAuth request.",
        }
        unauthenticated: dict[str, Any] = {
            "model": _OAuthErrorResponse,
            "description": "Client authentication failed.",
        }
    else:
        bad_request = _response_documentation(
            "Invalid OAuth request.", formatter.schema
        )
        unauthenticated = _response_documentation(
            "Client authentication failed.", formatter.schema
        )
    unauthenticated["headers"] = {"WWW-Authenticate": {"schema": {"type": "string"}}}
    return {
        400: bad_request,
        401: unauthenticated,
    }


def _absolute_url(
    request: Request,
    path: str,
    *,
    route_prefix: str,
    endpoint_base_url: str | None,
) -> str:
    base = urlsplit(endpoint_base_url or str(request.base_url))
    root_path = request.scope.get("root_path", "").rstrip("/")
    base_path = base.path.rstrip("/")
    if (
        root_path
        and base_path.endswith(root_path)
        and (len(base_path) == len(root_path) or base_path[-len(root_path) - 1] == "/")
    ):
        root_path = ""
    endpoint_path = base_path + root_path + route_prefix + path
    return str(urlunsplit((base.scheme, base.netloc, endpoint_path, "", "")))


def _discovery_document(
    request: Request,
    engine: OAuthEngine,
    *,
    token_path: str,
    authorize_path: str | None,
    revoke_path: str | None,
    config: OAuthDiscoveryConfig,
    include_authorize: bool,
    include_revoke: bool,
    grants: tuple[OAuthGrantType, ...],
) -> dict[str, object]:
    grant_order: tuple[OAuthGrantType, ...] = (
        "authorization_code",
        "refresh_token",
        "client_credentials",
    )
    auth_order: tuple[OAuthClientAuthenticationMethod, ...] = (
        "none",
        "client_secret_basic",
        "client_secret_post",
    )
    advertised_grants = [grant for grant in grant_order if grant in grants]
    authorize_enabled = "authorization_code" in advertised_grants and (
        include_authorize or config.authorization_endpoint_url is not None
    )
    if not authorize_enabled:
        advertised_grants = [
            grant for grant in advertised_grants if grant != "authorization_code"
        ]

    matched_path = request.scope.get("path", "")
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path and (
        matched_path == root_path or matched_path.startswith(root_path + "/")
    ):
        matched_path = matched_path[len(root_path) :]
    metadata_path = next(
        (path for path in config.paths if matched_path.endswith(path)), ""
    )
    route_prefix = matched_path[: -len(metadata_path)] if metadata_path else ""
    metadata: dict[str, object] = {
        "issuer": config.issuer_url
        or _absolute_url(
            request,
            config.issuer_path,
            route_prefix=route_prefix,
            endpoint_base_url=config.endpoint_base_url,
        ),
        "token_endpoint": _absolute_url(
            request,
            token_path,
            route_prefix=route_prefix,
            endpoint_base_url=config.endpoint_base_url,
        ),
        "grant_types_supported": advertised_grants,
        "token_endpoint_auth_methods_supported": [
            method
            for method in auth_order
            if method in engine.client_authentication_methods
        ],
    }
    if engine.scopes_supported:
        metadata["scopes_supported"] = list(engine.scopes_supported)
    if authorize_enabled:
        authorization_endpoint = config.authorization_endpoint_url
        if authorization_endpoint is None and authorize_path is not None:
            authorization_endpoint = _absolute_url(
                request,
                authorize_path,
                route_prefix=route_prefix,
                endpoint_base_url=config.endpoint_base_url,
            )
        metadata.update(
            {
                "authorization_endpoint": authorization_endpoint,
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
            }
        )
    if include_revoke and revoke_path is not None:
        metadata["revocation_endpoint"] = _absolute_url(
            request,
            revoke_path,
            route_prefix=route_prefix,
            endpoint_base_url=config.endpoint_base_url,
        )
        metadata["revocation_endpoint_auth_methods_supported"] = [
            method
            for method in auth_order
            if method in engine.client_authentication_methods
        ]
    metadata.update(config.additional_metadata)
    return metadata


@dataclass(frozen=True)
class OAuthPaths:
    """Distinct, literal HTTP paths for one OAuth router."""

    authorize: str = "/oauth/authorize"
    token: str = "/oauth/token"
    revoke: str = "/oauth/revoke"

    def __post_init__(self) -> None:
        paths = (self.authorize, self.token, self.revoke)
        if any(not _valid_literal_path(path) for path in paths) or len(
            set(paths)
        ) != len(paths):
            raise ValueError("OAuth paths must be distinct literal HTTP paths")


def _consent_form_openapi() -> dict[str, object]:
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {
                    "schema": {
                        "type": "object",
                        "required": ["transaction", "decision"],
                        "properties": {
                            "transaction": {"type": "string"},
                            "decision": {
                                "type": "string",
                                "enum": ["allow", "deny"],
                            },
                        },
                    }
                }
            },
        }
    }


def _error_response(
    request: Request,
    exc: OAuthError,
    realm: str,
    formatter: OAuthResponseFormatter[OAuthError],
) -> JSONResponse:
    challenge_basic = (
        exc.error == "invalid_client"
        and request.headers.get("authorization", "").partition(" ")[0].lower()
        == "basic"
    )
    headers = dict(_NO_CACHE)
    if challenge_basic:
        headers["WWW-Authenticate"] = f'Basic realm="{realm}"'
    return JSONResponse(
        dict(formatter.serializer(exc)),
        status_code=401 if challenge_basic else 400,
        headers=headers,
    )


def _callback_url(uri: str, state: str | None, **parameters: str) -> str:
    if state is not None:
        parameters["state"] = state
    parts = urlsplit(uri)
    query = "&".join(filter(None, (parts.query, urlencode(parameters))))
    return urlunsplit(parts._replace(query=query))


def _same_origin(first: str, second: str) -> bool:
    def origin(value: str) -> tuple[str, str, int | None]:
        parts = urlsplit(value)
        port = parts.port
        if port is None:
            port = 443 if parts.scheme.lower() == "https" else 80
        return parts.scheme.lower(), (parts.hostname or "").lower(), port

    return origin(first) == origin(second)


def _consent_completion(callback_url: str) -> HTMLResponse:
    nonce = secrets.token_urlsafe(18)
    safe_callback = html_escape(callback_url, quote=True)
    html = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Consent complete</title><main>"
        "<h1>Consent complete</h1>"
        "<p>Continue to the application to finish sign-in.</p>"
        f'<a id="continue" href="{safe_callback}">Continue</a>'
        "</main>"
        f'<script nonce="{nonce}">'
        'window.location.replace(document.getElementById("continue").href);'
        "</script></html>"
    )
    return HTMLResponse(
        html,
        headers={
            **_NO_CACHE,
            "Content-Security-Policy": (
                "default-src 'none'; form-action 'self'; base-uri 'none'; "
                f"frame-ancestors 'none'; script-src 'nonce-{nonce}'"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


async def _read_consent_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").partition(";")[0]
    if content_type.strip().lower() != "application/x-www-form-urlencoded":
        raise OAuthError("invalid_request", "Expected a URL encoded form.")
    try:
        pairs = parse_qsl(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
            errors="strict",
        )
    except (UnicodeDecodeError, ValueError):
        raise OAuthError("invalid_request", "Malformed consent form.") from None
    params = dict(pairs)
    if len(params) != len(pairs) or set(params) != {"transaction", "decision"}:
        raise OAuthError("invalid_request", "Consent form is invalid.")
    return params


def _consent_cookie_name(transaction_id: str) -> str:
    return f"{_CONSENT_COOKIE_PREFIX}{transaction_id}"


def _route_prefix(request: Request, endpoint_path: str) -> str:
    request_path = str(request.scope.get("path", ""))
    root_path = str(request.scope.get("root_path", "")).rstrip("/")
    if root_path and (
        request_path == root_path or request_path.startswith(root_path + "/")
    ):
        request_path = request_path[len(root_path) :]
    if request_path.endswith(endpoint_path):
        return request_path[: -len(endpoint_path)]
    return ""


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
    tokens: TokenSet,
    formatter: OAuthResponseFormatter[TokenSet],
    *,
    include_empty_scope: bool = False,
) -> JSONResponse:
    body = dict(formatter.serializer(tokens))
    if (
        include_empty_scope
        and formatter is _DEFAULT_TOKEN_FORMATTER
        and not tokens.scopes
    ):
        body["scope"] = ""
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
    consent_page: Callable[[OAuthConsentRequest], Response] | None = None,
    consent_path: str = "/oauth/consent",
    consent_store: OAuthConsentStore | None = None,
    basic_auth_form_encoded: bool = True,
    discovery: OAuthDiscoveryConfig | None = None,
    token_response_formatter: OAuthResponseFormatter[TokenSet] | None = None,
    error_response_formatter: OAuthResponseFormatter[OAuthError] | None = None,
) -> APIRouter:
    """Expose a local engine through configurable OAuth endpoints.

    Authorization can be approved automatically, denied automatically, or
    presented through a browser-bound consent page. An application can override
    consent and authorization-error presentation while using the shared OAuth
    validation, transaction, and token endpoints.
    Set ``basic_auth_form_encoded=False`` for clients that send raw Latin-1
    credentials in HTTP Basic headers. This does not affect form authentication.
    Set ``auto_approve=False`` to simulate automatic denial. Supply
    ``consent_page`` to present a browser-bound Allow/Deny prompt instead.
    Discovery routes are opt-in. Response formatters customize JSON bodies while
    the router retains control of status codes, cache headers, and challenges.
    """
    _validate_realm(realm)
    router = APIRouter()
    token_formatter = token_response_formatter or _DEFAULT_TOKEN_FORMATTER
    error_formatter = error_response_formatter or _DEFAULT_ERROR_FORMATTER
    interactive_consent = (
        consent_page is not None
        and include_authorize
        and "authorization_code" in engine.grant_types
    )
    if interactive_consent:
        active_paths = {paths.token}
        if include_revoke:
            active_paths.add(paths.revoke)
        if include_authorize and "authorization_code" in engine.grant_types:
            active_paths.add(paths.authorize)
        if not _valid_literal_path(consent_path) or consent_path in active_paths:
            raise ValueError("OAuth consent path must be a distinct literal HTTP path")
    authorization_bad_request: dict[str, object] = {
        "description": "Authorization request could not be completed by redirect."
    }
    if authorization_error is None:
        if error_formatter is _DEFAULT_ERROR_FORMATTER:
            authorization_bad_request["model"] = _OAuthErrorResponse
        else:
            authorization_bad_request.update(
                _response_documentation(
                    "Authorization request could not be completed by redirect.",
                    error_formatter.schema,
                )
            )
    else:
        authorization_bad_request["content"] = {"text/html": {}}

    store = consent_store or OAuthConsentStore()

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
            if interactive_consent:
                assert consent_page is not None
                now = monotonic()
                transaction_id = secrets.token_urlsafe(24)
                browser_secret = secrets.token_urlsafe(32)
                transaction = _ConsentTransaction(
                    authorization=authorization,
                    state=state,
                    expires_at=now + _CONSENT_TTL,
                    cookie_digest=sha256(browser_secret.encode()).hexdigest(),
                )
                with store._lock:
                    expired = [
                        key
                        for key, value in store._transactions.items()
                        if value.expires_at <= now
                    ]
                    for key in expired:
                        del store._transactions[key]
                    if len(store._transactions) >= _MAX_PENDING_CONSENTS:
                        raise OAuthError(
                            "temporarily_unavailable",
                            "Too many consent requests are pending.",
                        )
                    store._transactions[transaction_id] = transaction

                route_prefix = _route_prefix(request, paths.authorize)
                root_path = request.scope.get("root_path", "").rstrip("/")
                browser_path = quote(
                    f"{root_path}{route_prefix}{consent_path}", safe="/"
                )
                action_url = browser_path
                try:
                    response = consent_page(
                        OAuthConsentRequest(
                            client_id=authorization.client_id,
                            scopes=authorization.scopes,
                            transaction_id=transaction_id,
                            action_url=action_url,
                        )
                    )
                except Exception:
                    with store._lock:
                        store._transactions.pop(transaction_id, None)
                    raise
                response.headers.setdefault("Cache-Control", "no-store")
                response.headers.setdefault("Pragma", "no-cache")
                response.headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'none'; form-action 'self'; base-uri 'none'; "
                    "frame-ancestors 'none'",
                )
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
                response.headers.setdefault("X-Frame-Options", "DENY")
                response.set_cookie(
                    key=_consent_cookie_name(transaction_id),
                    value=browser_secret,
                    max_age=_CONSENT_TTL,
                    path=browser_path,
                    secure=request.url.scheme == "https",
                    httponly=True,
                    samesite="lax",
                )
                return response
            return _redirect(
                authorization.redirect_uri, state, code=engine.issue_code(authorization)
            )
        except OAuthError as exc:
            if authorization_error is not None:
                return authorization_error(exc)
            redirect = _authorization_error_redirect(engine, request, exc)
            if redirect is not None:
                return redirect
            return _error_response(request, exc, realm, error_formatter)

    if include_authorize and "authorization_code" in engine.grant_types:
        authorize_responses: dict[int | str, dict[str, Any]] = {
            302: {
                "description": "Redirect to the registered callback with a code or OAuth error.",
                "headers": {
                    "Location": {"schema": {"type": "string", "format": "uri"}}
                },
            },
            400: authorization_bad_request,
        }
        if interactive_consent:
            authorize_responses[200] = {
                "description": "Interactive authorization consent page.",
                "content": {"text/html": {}},
            }
        router.add_api_route(
            paths.authorize,
            authorize,
            methods=["GET"],
            status_code=200 if interactive_consent else 302,
            response_class=(HTMLResponse if interactive_consent else RedirectResponse),
            openapi_extra=_authorize_openapi(),
            responses=authorize_responses,
        )

    _add_token_route(
        router,
        engine,
        paths.token,
        realm,
        engine.grant_types,
        engine.client_authentication_methods,
        basic_auth_form_encoded=basic_auth_form_encoded,
        token_response_formatter=token_formatter,
        error_response_formatter=error_formatter,
    )

    if include_revoke:
        _add_revoke_route(
            router,
            engine,
            paths.revoke,
            realm,
            engine.client_authentication_methods,
            basic_auth_form_encoded=basic_auth_form_encoded,
            error_response_formatter=error_formatter,
        )

    if interactive_consent:

        async def submit_consent(request: Request) -> Response:
            transaction_id: str | None = None
            try:
                form = await _read_consent_form(request)
                transaction_id = form["transaction"]
                decision = form["decision"]
                if decision not in ("allow", "deny"):
                    raise OAuthError("invalid_request", "Consent decision is invalid.")

                now = monotonic()
                browser_secret = request.cookies.get(
                    _consent_cookie_name(transaction_id)
                )
                with store._lock:
                    transaction = store._transactions.get(transaction_id)
                    if transaction is None:
                        raise OAuthError(
                            "invalid_request",
                            "Consent request is expired or has already been used.",
                        )
                    if transaction.expires_at <= now:
                        del store._transactions[transaction_id]
                        raise OAuthError(
                            "invalid_request", "Consent request has expired."
                        )
                    if browser_secret is None or not hmac.compare_digest(
                        transaction.cookie_digest,
                        sha256(browser_secret.encode()).hexdigest(),
                    ):
                        raise OAuthError(
                            "invalid_request",
                            "Consent must be submitted by the initiating browser.",
                        )
                    del store._transactions[transaction_id]

                if decision == "allow":
                    code = engine.issue_code(transaction.authorization)
                    callback_url = _callback_url(
                        transaction.authorization.redirect_uri,
                        transaction.state,
                        code=code,
                    )
                else:
                    callback_url = _callback_url(
                        transaction.authorization.redirect_uri,
                        transaction.state,
                        error="access_denied",
                    )
                if _same_origin(
                    str(request.url), transaction.authorization.redirect_uri
                ):
                    response: Response
                    response = RedirectResponse(
                        callback_url, status_code=302, headers=dict(_NO_CACHE)
                    )
                else:
                    response = _consent_completion(callback_url)
                root_path = request.scope.get("root_path", "").rstrip("/")
                route_prefix = _route_prefix(request, consent_path)
                browser_path = quote(
                    f"{root_path}{route_prefix}{consent_path}", safe="/"
                )
                response.delete_cookie(
                    key=_consent_cookie_name(transaction_id),
                    path=browser_path,
                    secure=request.url.scheme == "https",
                    httponly=True,
                    samesite="lax",
                )
                return response
            except OAuthError as exc:
                if authorization_error is not None:
                    return authorization_error(exc)
                return _error_response(request, exc, realm, error_formatter)

        consent_responses: dict[int | str, dict[str, Any]] = {
            200: {
                "description": "Cross-origin completion page navigates to the callback.",
                "content": {"text/html": {}},
            },
            302: {
                "description": "Same-origin callback redirect.",
                "headers": {
                    "Location": {"schema": {"type": "string", "format": "uri"}}
                },
            },
            400: {
                **authorization_bad_request,
                "description": "Consent request is invalid or expired.",
            },
        }
        router.add_api_route(
            consent_path,
            submit_consent,
            methods=["POST"],
            status_code=200,
            response_class=HTMLResponse,
            openapi_extra=_consent_form_openapi(),
            responses=consent_responses,
            name="oauth_consent",
        )

    if discovery is not None:
        configured_paths = {paths.token}
        if include_authorize and "authorization_code" in engine.grant_types:
            configured_paths.add(paths.authorize)
        if include_revoke:
            configured_paths.add(paths.revoke)
        if interactive_consent:
            configured_paths.add(consent_path)
        if configured_paths.intersection(discovery.paths):
            raise ValueError(
                "OAuth discovery paths must not overlap OAuth endpoint paths"
            )

        async def metadata(request: Request) -> dict[str, object]:
            return _discovery_document(
                request,
                engine,
                token_path=paths.token,
                authorize_path=(
                    paths.authorize
                    if include_authorize and "authorization_code" in engine.grant_types
                    else None
                ),
                revoke_path=paths.revoke if include_revoke else None,
                config=discovery,
                include_authorize=include_authorize,
                include_revoke=include_revoke,
                grants=engine.grant_types,
            )

        for index, path in enumerate(discovery.paths):
            router.add_api_route(
                path,
                metadata,
                methods=["GET"],
                name=f"oauth_discovery_{index}",
            )

    return router


def create_client_credentials_router(
    engine: OAuthEngine,
    *,
    path: str = OAuthPaths.token,
    realm: str = "semblance",
    discovery: OAuthDiscoveryConfig | None = None,
    token_response_formatter: OAuthResponseFormatter[TokenSet] | None = None,
    error_response_formatter: OAuthResponseFormatter[OAuthError] | None = None,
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
        token_response_formatter=token_response_formatter or _DEFAULT_TOKEN_FORMATTER,
        error_response_formatter=error_response_formatter or _DEFAULT_ERROR_FORMATTER,
    )
    if discovery is not None:
        if path in discovery.paths:
            raise ValueError(
                "OAuth discovery paths must not overlap the token endpoint"
            )

        async def metadata(request: Request) -> dict[str, object]:
            return _discovery_document(
                request,
                engine,
                token_path=path,
                authorize_path=None,
                revoke_path=None,
                config=discovery,
                include_authorize=False,
                include_revoke=False,
                grants=("client_credentials",),
            )

        for index, metadata_path in enumerate(discovery.paths):
            router.add_api_route(
                metadata_path,
                metadata,
                methods=["GET"],
                name=f"oauth_discovery_{index}",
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
    error_response_formatter: OAuthResponseFormatter[OAuthError],
) -> None:
    @router.post(
        path,
        response_class=Response,
        responses={
            200: {"description": "Revocation accepted."},
            **_error_responses(error_response_formatter),
        },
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
            return _error_response(request, exc, realm, error_response_formatter)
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
    token_response_formatter: OAuthResponseFormatter[TokenSet],
    error_response_formatter: OAuthResponseFormatter[OAuthError],
) -> None:
    responses: dict[int | str, dict[str, Any]] = _error_responses(
        error_response_formatter
    )
    response_model: type[BaseModel] | None = None
    if token_response_formatter is _DEFAULT_TOKEN_FORMATTER:
        response_model = _OAuthTokenResponse
    else:
        responses[200] = _response_documentation(
            "OAuth token issued.", token_response_formatter.schema
        )

    @router.post(
        path,
        response_model=response_model,
        responses=responses,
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
                return _token_response(tokens, token_response_formatter)
            if grant_type == "refresh_token":
                tokens = engine.refresh(
                    client, form.get("refresh_token", ""), requested
                )
                return _token_response(tokens, token_response_formatter)

            tokens = engine.issue_client_credentials(client, requested)
            return _token_response(
                tokens,
                token_response_formatter,
                include_empty_scope=bool(requested),
            )
        except OAuthError as exc:
            return _error_response(request, exc, realm, error_response_formatter)

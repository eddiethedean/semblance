"""Foundry's Multipass routes and policy for the Semblance OAuth engine."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from html import escape
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from semblance.oauth import (
    AuthorizationRequest,
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
)
from semblance.oauth_http import OAuthPaths, create_oauth_router
from semblance_foundry.config import (
    OAuthClientCredentials,
    OAuthConsentMode,
    OAuthPublicClient,
)

AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
TOKEN_PATH = "/multipass/api/oauth2/token"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
CONSENT_PATH = "/multipass/api/oauth2/consent"
_PATHS = OAuthPaths(AUTHORIZE_PATH, TOKEN_PATH, REVOKE_PATH)
_CONSENT_COOKIE_PREFIX = "semblance_oauth_consent_"
_CONSENT_TTL = 5 * 60
_MAX_PENDING_CONSENTS = 1024


@dataclass(frozen=True)
class _ConsentTransaction:
    authorization: AuthorizationRequest
    state: str | None
    expires_at: float
    cookie_digest: str = field(repr=False)


def _authorization_error(exc: OAuthError) -> HTMLResponse:
    return HTMLResponse(
        f"<h1>{escape(exc.error)}</h1><p>{escape(exc.description)}</p>",
        status_code=400,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _redirect(uri: str, state: str | None, **parameters: str) -> RedirectResponse:
    callback = _callback_url(uri, state, **parameters)
    return RedirectResponse(
        callback,
        status_code=302,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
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
    safe_callback = escape(callback_url, quote=True)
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
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Content-Security-Policy": (
                "default-src 'none'; form-action 'self'; base-uri 'none'; "
                f"frame-ancestors 'none'; script-src 'nonce-{nonce}'"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


async def _unique_request_parameters(request: Request) -> dict[str, str]:
    pairs = request.query_params.multi_items()
    params = dict(pairs)
    if len(params) != len(pairs):
        raise OAuthError("invalid_request", "Request parameters must be unique.")
    return params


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


def _cookie_name(transaction_id: str) -> str:
    return f"{_CONSENT_COOKIE_PREFIX}{transaction_id}"


def _authorize_openapi() -> dict[str, object]:
    return {
        "parameters": [
            {
                "name": name,
                "in": "query",
                "required": required,
                "schema": {
                    "type": "string",
                    **({"enum": ["code"]} if name == "response_type" else {}),
                    **({"enum": ["S256"]} if name == "code_challenge_method" else {}),
                },
            }
            for name, required in (
                ("response_type", True),
                ("client_id", True),
                ("redirect_uri", False),
                ("scope", False),
                ("state", False),
                ("code_challenge", True),
                ("code_challenge_method", True),
            )
        ]
    }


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


class OAuthTokenIssuer:
    """Present one mock's Multipass OAuth routes and optional browser consent."""

    def __init__(
        self,
        clients: tuple[OAuthClientCredentials | OAuthPublicClient, ...],
        ttl: int,
        *,
        auto_approve: bool,
        consent_mode: OAuthConsentMode = "automatic",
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
            code_ttl=10 * 60,
            refresh_idle_ttl=30 * 24 * 60 * 60,
            refresh_grace=60,
            refresh_scope="offline_access",
        )
        self._engine = OAuthEngine(registrations, policy, clock=lambda: monotonic())
        self._auto_approve = auto_approve
        self._consent_mode = consent_mode
        self._consents: dict[str, _ConsentTransaction] = {}
        self._consent_lock = Lock()

    def handles(self, request: Request) -> bool:
        """Whether an enabled Multipass route handles its own authentication."""
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"]
        if request.method == "GET":
            return path in (_PATHS.authorize, root + _PATHS.authorize)
        return request.method == "POST" and path in (
            _PATHS.token,
            root + _PATHS.token,
            _PATHS.revoke,
            root + _PATHS.revoke,
            CONSENT_PATH,
            root + CONSENT_PATH,
        )

    def accepts(self, token: str) -> bool:
        return self._engine.accepts(token)

    def router(self) -> APIRouter:
        router = APIRouter()
        interactive = self._consent_mode == "interactive"
        if interactive:
            router.add_api_route(
                AUTHORIZE_PATH,
                self._interactive_authorize,
                methods=["GET"],
                response_class=HTMLResponse,
                openapi_extra=_authorize_openapi(),
                responses={
                    302: {
                        "description": "Redirect to the registered callback.",
                        "headers": {
                            "Location": {"schema": {"type": "string", "format": "uri"}}
                        },
                    },
                    400: {
                        "description": "Invalid OAuth authorization request.",
                        "content": {"text/html": {}},
                    },
                },
            )
            router.add_api_route(
                CONSENT_PATH,
                self._submit_consent,
                methods=["POST"],
                status_code=200,
                response_class=HTMLResponse,
                openapi_extra=_consent_form_openapi(),
                responses={
                    302: {
                        "description": "Same-origin callback redirect.",
                        "headers": {
                            "Location": {"schema": {"type": "string", "format": "uri"}}
                        },
                    },
                    200: {
                        "description": "Cross-origin completion page navigates to the callback.",
                        "content": {"text/html": {}},
                    },
                    400: {
                        "description": "Consent request is invalid or expired.",
                        "content": {"text/html": {}},
                    },
                },
            )
        router.include_router(
            create_oauth_router(
                self._engine,
                paths=_PATHS,
                auto_approve=self._auto_approve,
                realm="semblance-foundry",
                authorization_error=_authorization_error,
                include_authorize=not interactive,
            )
        )
        return router

    async def _interactive_authorize(self, request: Request) -> Response:
        try:
            params = await _unique_request_parameters(request)
            requested_scopes = tuple(params.get("scope", "").split())
            refresh_scope = self._engine.refresh_scope
            authorization = self._engine.prepare_authorization(
                client_id=params.get("client_id", ""),
                redirect_uri=params.get("redirect_uri"),
                response_type=params.get("response_type"),
                challenge=params.get("code_challenge", ""),
                challenge_method=params.get("code_challenge_method"),
                requested_scopes=requested_scopes,
                allow_refresh=(
                    refresh_scope is not None and refresh_scope in requested_scopes
                ),
            )
            state = params.get("state")
            if not self._auto_approve:
                return _redirect(
                    authorization.redirect_uri, state, error="access_denied"
                )

            now = monotonic()
            transaction_id = secrets.token_urlsafe(24)
            browser_secret = secrets.token_urlsafe(32)
            transaction = _ConsentTransaction(
                authorization=authorization,
                state=state,
                expires_at=now + _CONSENT_TTL,
                cookie_digest=hashlib.sha256(browser_secret.encode()).hexdigest(),
            )
            with self._consent_lock:
                expired = [
                    key
                    for key, value in self._consents.items()
                    if value.expires_at <= now
                ]
                for key in expired:
                    del self._consents[key]
                if len(self._consents) >= _MAX_PENDING_CONSENTS:
                    raise OAuthError(
                        "temporarily_unavailable",
                        "Too many consent requests are pending.",
                    )
                self._consents[transaction_id] = transaction

            root = request.scope.get("root_path", "").rstrip("/")
            action = escape(root + CONSENT_PATH, quote=True)
            scope_list = (
                "".join(f"<li>{escape(scope)}</li>" for scope in authorization.scopes)
                or "<li>No scopes requested</li>"
            )
            html = (
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                "<title>OAuth consent</title><main>"
                "<h1>Authorize this application?</h1>"
                f"<p>Application: <code>{escape(authorization.client_id)}</code></p>"
                f"<p>Requested permissions:</p><ul>{scope_list}</ul>"
                f'<form method="post" action="{action}">'
                f'<input type="hidden" name="transaction" value="{transaction_id}">'
                '<button type="submit" name="decision" value="allow">Allow</button> '
                '<button type="submit" name="decision" value="deny">Deny</button>'
                "</form></main></html>"
            )
            response = HTMLResponse(
                html,
                headers={
                    "Cache-Control": "no-store",
                    "Pragma": "no-cache",
                    "Content-Security-Policy": (
                        "default-src 'none'; form-action 'self'; "
                        "base-uri 'none'; frame-ancestors 'none'"
                    ),
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                },
            )
            cookie_path = root + CONSENT_PATH
            response.set_cookie(
                key=_cookie_name(transaction_id),
                value=browser_secret,
                max_age=_CONSENT_TTL,
                path=cookie_path,
                secure=request.url.scheme == "https",
                httponly=True,
                samesite="lax",
            )
            return response
        except OAuthError as exc:
            return _authorization_error(exc)

    async def _submit_consent(self, request: Request) -> Response:
        transaction_id: str | None = None
        try:
            form = await _read_consent_form(request)
            transaction_id = form["transaction"]
            decision = form["decision"]
            if decision not in ("allow", "deny"):
                raise OAuthError("invalid_request", "Consent decision is invalid.")

            now = monotonic()
            cookie_name = _cookie_name(transaction_id)
            browser_secret = request.cookies.get(cookie_name)
            with self._consent_lock:
                transaction = self._consents.get(transaction_id)
                if transaction is None:
                    raise OAuthError(
                        "invalid_request",
                        "Consent request is expired or has already been used.",
                    )
                if transaction.expires_at <= now:
                    del self._consents[transaction_id]
                    raise OAuthError("invalid_request", "Consent request has expired.")
                if browser_secret is None or not hmac.compare_digest(
                    transaction.cookie_digest,
                    hashlib.sha256(browser_secret.encode()).hexdigest(),
                ):
                    raise OAuthError(
                        "invalid_request",
                        "Consent must be submitted by the initiating browser.",
                    )
                del self._consents[transaction_id]

            authorization = transaction.authorization
            if decision == "allow":
                code = self._engine.issue_code(authorization)
                callback_url = _callback_url(
                    authorization.redirect_uri, transaction.state, code=code
                )
            else:
                callback_url = _callback_url(
                    authorization.redirect_uri,
                    transaction.state,
                    error="access_denied",
                )
            response: Response
            if _same_origin(str(request.url), authorization.redirect_uri):
                response = RedirectResponse(
                    callback_url,
                    status_code=302,
                    headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
                )
            else:
                response = _consent_completion(callback_url)
            self._clear_consent_cookie(response, request, transaction_id)
            return response
        except OAuthError as exc:
            return _authorization_error(exc)

    @staticmethod
    def _clear_consent_cookie(
        response: Response, request: Request, transaction_id: str
    ) -> None:
        root = request.scope.get("root_path", "").rstrip("/")
        response.delete_cookie(
            key=_cookie_name(transaction_id),
            path=root + CONSENT_PATH,
            secure=request.url.scheme == "https",
            httponly=True,
            samesite="lax",
        )

"""Opt-in request, connection, quota, and browser controls for local mocks."""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import secrets
import ssl
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from ipaddress import (
    IPv4Address,
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_address,
    ip_network,
)
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:
    from semblance.security import CredentialEvidence, SecurityRuntime

__all__ = [
    "BrowserSession",
    "ControlDenied",
    "Controls",
    "ControlsRuntime",
    "Cors",
    "Quota",
    "RequestLimits",
    "SessionCookie",
    "SessionStore",
    "TLSConfig",
    "TrustedProxy",
    "certificate_credential",
    "certificate_fingerprint",
    "session_credential",
]

_Clock = Callable[[], float]
_Address = IPv4Address | IPv6Address
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_HEADER_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_FINGERPRINT = re.compile(r"[0-9a-fA-F]{64}")


class ControlDeniedError(Exception):
    """A request rejected by a configured gateway or browser control."""

    def __init__(
        self,
        status: int,
        reason: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self.headers = dict(headers or {})
        super().__init__(reason)


ControlDenied = ControlDeniedError


@dataclass(frozen=True)
class RequestLimits:
    """Maximum request bytes and optionally accepted body media types."""

    body_bytes: int | None = None
    header_bytes: int | None = None
    path_bytes: int | None = None
    query_bytes: int | None = None
    content_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for limit in (
            self.body_bytes,
            self.header_bytes,
            self.path_bytes,
            self.query_bytes,
        ):
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ValueError("Request byte limits must be nonnegative integers")
        for media_type in self.content_types:
            if (
                media_type != media_type.lower()
                or "/" not in media_type
                or ";" in media_type
            ):
                raise ValueError("Configure lowercase content types without parameters")


@dataclass(frozen=True)
class Cors:
    """Browser origin and preflight behavior for a local API."""

    origins: tuple[str, ...]
    methods: tuple[str, ...] = ("GET",)
    headers: tuple[str, ...] = ()
    expose_headers: tuple[str, ...] = ()
    credentials: bool = False
    max_age: int = 600

    def __post_init__(self) -> None:
        if self.credentials and any(
            "*" in values for values in (self.origins, self.methods, self.headers)
        ):
            raise ValueError(
                "Credentialed CORS requires explicit origins, methods, and headers"
            )
        if type(self.max_age) is not int or self.max_age < 0:
            raise ValueError("CORS max_age must be a nonnegative integer")


@dataclass(frozen=True)
class TrustedProxy:
    """Peer networks allowed to assert a forwarded IP or verified certificate."""

    networks: tuple[str, ...]
    ip_header: str = "x-forwarded-for"
    certificate_header: str = "x-verified-client-cert-sha256"

    def __post_init__(self) -> None:
        for network in self.networks:
            ip_network(network)
        for header in (self.ip_header, self.certificate_header):
            if not _HEADER_TOKEN.fullmatch(header):
                raise ValueError("Trusted proxy header names must be HTTP field names")

    def accepts(self, address: _Address | None) -> bool:
        return address is not None and _in_networks(address, self.networks)

    def client_ip(self, request: Request) -> _Address | None:
        peer = _peer(request)
        if not self.accepts(peer):
            return peer
        values = request.headers.getlist(self.ip_header)
        if not values:
            return peer
        if len(values) != 1:
            raise ControlDenied(400, "invalid_forwarded_address")
        forwarded = [_address(part.strip()) for part in values[0].split(",")]
        if any(address is None for address in forwarded):
            raise ControlDenied(400, "invalid_forwarded_address")
        for address in reversed(forwarded):
            if not self.accepts(address):
                return address
        return forwarded[0]


def _canonical_address(address: _Address) -> _Address:
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _address(value: str) -> _Address | None:
    try:
        return _canonical_address(ip_address(value))
    except ValueError:
        return None


def _peer(request: Request) -> _Address | None:
    return _address(request.client.host) if request.client else None


def _canonical_network(value: str) -> IPv4Network | IPv6Network:
    network = ip_network(value)
    # Only prefixes contained in the mapped range are equivalent to IPv4.
    if isinstance(network, IPv6Network) and network.prefixlen >= 96:
        if (mapped := network.network_address.ipv4_mapped) is not None:
            return IPv4Network((mapped, network.prefixlen - 96))
    return network


def _in_networks(address: _Address, networks: Iterable[str]) -> bool:
    address = _canonical_address(address)
    return any(address in _canonical_network(network) for network in networks)


def certificate_fingerprint(
    request: Request, proxy: TrustedProxy | None = None
) -> str | None:
    """Return a verified TLS peer's SHA-256 fingerprint from trusted metadata."""
    tls = request.scope.get("extensions", {}).get("tls", {})
    try:
        certificate = next(iter(tls.get("client_cert_chain", ())), None)
        if certificate is not None:
            return sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()
    except (TypeError, ValueError):
        raise ControlDenied(401, "invalid_client_certificate") from None

    if proxy is not None and proxy.accepts(_peer(request)):
        values = request.headers.getlist(proxy.certificate_header)
        if not values:
            return None
        if len(values) != 1 or not _FINGERPRINT.fullmatch(values[0]):
            raise ControlDenied(401, "invalid_client_certificate")
        return values[0].lower()
    return None


def certificate_credential(
    principals: Mapping[str, str],
    *,
    clients: Mapping[str, str] | None = None,
    proxy: TrustedProxy | None = None,
) -> Callable[[Request, SecurityRuntime], CredentialEvidence | None]:
    """Map verified certificate fingerprints to configured fixture identities."""
    registered = {key.lower(): value for key, value in principals.items()}
    if not all(_FINGERPRINT.fullmatch(key) for key in registered):
        raise ValueError("Certificate registrations require SHA-256 hex fingerprints")
    bound_clients = {key.lower(): value for key, value in (clients or {}).items()}
    if bound_clients.keys() - registered.keys():
        raise ValueError("Bind only registered certificates to OAuth clients")

    def verify(request: Request, runtime: SecurityRuntime) -> CredentialEvidence | None:
        from semblance.security import CredentialEvidence

        boundary = (
            proxy
            if proxy is not None
            else (
                runtime.controls.config.proxy if runtime.controls is not None else None
            )
        )
        fingerprint = certificate_fingerprint(request, boundary)
        if fingerprint is None or fingerprint not in registered:
            return None
        return CredentialEvidence(
            registered[fingerprint],
            fingerprint,
            client_id=bound_clients.get(fingerprint),
        )

    return verify


class _TLSOptions(TypedDict):
    ssl_certfile: str
    ssl_keyfile: str
    ssl_ca_certs: str | None
    ssl_cert_reqs: ssl.VerifyMode
    proxy_headers: bool
    http: Any


@dataclass(frozen=True)
class TLSConfig:
    """Local HTTPS/mTLS options for Uvicorn using supplied PEM files."""

    certificate: str
    private_key: str
    client_ca: str | None = None
    require_client_certificate: bool = False

    def __post_init__(self) -> None:
        if not self.certificate or not self.private_key:
            raise ValueError("TLS requires a server certificate and private key")
        if self.require_client_certificate and not self.client_ca:
            raise ValueError("Mutual TLS requires a client CA file")

    def uvicorn_options(self) -> _TLSOptions:
        """Build Uvicorn options that also forward the verified peer into ASGI."""
        from uvicorn.protocols.http.h11_impl import H11Protocol

        class CertificateHTTPProtocol(H11Protocol):
            def connection_made(self, transport: asyncio.BaseTransport) -> None:
                super().connection_made(cast(asyncio.Transport, transport))
                connection = transport.get_extra_info("ssl_object")
                client_cert = (
                    connection.getpeercert(binary_form=True) if connection else None
                )
                if not client_cert:
                    return
                pem = ssl.DER_cert_to_PEM_cert(client_cert)
                app = self.app

                async def with_tls(scope: Scope, receive: Receive, send: Send) -> None:
                    extensions = scope.setdefault("extensions", {})
                    extensions["tls"] = {
                        "spec_version": "0.3",
                        "client_cert_chain": (pem,),
                    }
                    await app(scope, receive, send)

                self.app = with_tls

        verification = ssl.CERT_NONE
        if self.client_ca:
            verification = (
                ssl.CERT_REQUIRED
                if self.require_client_certificate
                else ssl.CERT_OPTIONAL
            )
        return {
            "ssl_certfile": self.certificate,
            "ssl_keyfile": self.private_key,
            "ssl_ca_certs": self.client_ca,
            "ssl_cert_reqs": verification,
            "proxy_headers": False,
            "http": CertificateHTTPProtocol,
        }


_QuotaKey = Literal["route", "subject", "tenant", "credential", "ip"]


@dataclass(frozen=True)
class Quota:
    """A sliding window or token bucket with a shared bucket for missing keys."""

    limit: int
    window: float = 1.0
    key: _QuotaKey = "route"
    operations: tuple[str, ...] = ()
    burst: int | None = None
    before_authentication: bool = False
    response_headers: bool = True

    def __post_init__(self) -> None:
        if (
            type(self.limit) is not int
            or self.limit <= 0
            or isinstance(self.window, bool)
            or not math.isfinite(self.window)
            or self.window <= 0
        ):
            raise ValueError("A quota needs a positive limit and window")
        if self.burst is not None and (type(self.burst) is not int or self.burst <= 0):
            raise ValueError("Burst capacity must be a positive integer")
        if self.before_authentication and self.key not in ("route", "ip"):
            raise ValueError("Pre-authentication quotas use route or IP keys")


@dataclass(frozen=True)
class SessionCookie:
    """Settings for opaque server-side browser sessions."""

    name: str = "semblance_session"
    ttl: int = 3600
    secure: bool = True
    http_only: bool = True
    same_site: Literal["lax", "strict", "none"] = "lax"
    csrf_header: str = "x-csrf-token"
    require_csrf: bool = True
    path: str = "/"

    def __post_init__(self) -> None:
        if not _HEADER_TOKEN.fullmatch(self.name) or not _HEADER_TOKEN.fullmatch(
            self.csrf_header
        ):
            raise ValueError("Invalid session cookie or CSRF header name")
        if type(self.ttl) is not int or self.ttl <= 0:
            raise ValueError("Session TTL must be a positive integer")
        if self.same_site not in ("lax", "strict", "none"):
            raise ValueError("Unknown SameSite value")
        if not self.secure and self.same_site == "none":
            raise ValueError("SameSite=None requires a secure cookie")
        if (
            not self.path.startswith("/")
            or not self.path.isascii()
            or any(
                c.isspace() or c in ';,"' or ord(c) < 32 or ord(c) == 127
                for c in self.path
            )
        ):
            raise ValueError("Invalid session cookie path")


@dataclass(frozen=True)
class BrowserSession:
    """A fixture subject's cookie value and per-session CSRF proof."""

    subject: str
    id: str
    expires_at: float
    token: str = field(repr=False)
    csrf_token: str = field(repr=False)


class SessionStore:
    """Create, validate, rotate, and revoke per-instance fixture sessions."""

    def __init__(self, config: SessionCookie, *, clock: _Clock = monotonic) -> None:
        self.config = config
        self._clock = clock
        self._sessions: dict[str, BrowserSession] = {}
        self._lock = Lock()

    def create(self, subject: str) -> BrowserSession:
        if not subject:
            raise ValueError("A session needs a fixture subject")
        with self._lock:
            now = self._clock()
            self._sessions = {
                key: session
                for key, session in self._sessions.items()
                if session.expires_at > now
            }
            return self._create(subject, now)

    def _create(self, subject: str, now: float) -> BrowserSession:
        session = BrowserSession(
            subject=subject,
            id=secrets.token_urlsafe(12),
            expires_at=now + self.config.ttl,
            token=secrets.token_urlsafe(32),
            csrf_token=secrets.token_urlsafe(24),
        )
        self._sessions[session.token] = session
        return session

    def get(self, token: str) -> BrowserSession | None:
        with self._lock:
            session = self._sessions.get(token)
            if session is not None and session.expires_at <= self._clock():
                self._sessions.pop(token, None)
                return None
            return session

    def rotate(self, token: str) -> BrowserSession | None:
        with self._lock:
            session = self._sessions.pop(token, None)
            now = self._clock()
            if session is None or session.expires_at <= now:
                return None
            return self._create(session.subject, now)

    def revoke(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def verify(self, request: Request) -> BrowserSession | None:
        cookie_values: list[str] = []
        for header in request.headers.getlist("cookie"):
            for pair in header.split(";"):
                name, separator, value = pair.strip().partition("=")
                if separator and name == self.config.name:
                    cookie_values.append(value)
        if len(cookie_values) > 1:
            raise ControlDenied(401, "ambiguous_session")
        if not cookie_values:
            return None
        session = self.get(cookie_values[0])
        if (
            session is not None
            and self.config.require_csrf
            and request.method not in _SAFE_METHODS
        ):
            values = request.headers.getlist(self.config.csrf_header)
            if len(values) != 1 or not compare_digest(
                values[0].encode("utf-8"), session.csrf_token.encode("ascii")
            ):
                raise ControlDenied(403, "csrf_failed")
        return session

    def set_cookie(self, response: Response, session: BrowserSession) -> None:
        response.set_cookie(
            self.config.name,
            session.token,
            max_age=max(0, math.ceil(session.expires_at - self._clock())),
            path=self.config.path,
            secure=self.config.secure,
            httponly=self.config.http_only,
            samesite=self.config.same_site,
        )

    def remove_cookie(self, response: Response) -> None:
        response.delete_cookie(
            self.config.name,
            path=self.config.path,
            secure=self.config.secure,
            httponly=self.config.http_only,
            samesite=self.config.same_site,
        )

    def reset(self) -> None:
        with self._lock:
            self._sessions.clear()


def session_credential(
    request: Request, runtime: SecurityRuntime
) -> CredentialEvidence | None:
    """Verify the configured cookie and CSRF proof as a route credential."""
    from semblance.security import CredentialEvidence

    sessions = runtime.controls.sessions if runtime.controls is not None else None
    if sessions is None:
        return None
    session = sessions.verify(request)
    return CredentialEvidence(session.subject, session.id) if session else None


_Gateway = Callable[
    [Request, str], ControlDenied | None | Awaitable[ControlDenied | None]
]
_ErrorFormatter = Callable[[Request, ControlDenied], Response]


@dataclass(frozen=True)
class Controls:
    """Opt-in request, browser, transport trust, and quota configuration."""

    limits: RequestLimits = field(default_factory=RequestLimits)
    quotas: tuple[Quota, ...] = ()
    ip_allow: tuple[str, ...] = ()
    ip_deny: tuple[str, ...] = ()
    proxy: TrustedProxy | None = None
    cors: Cors | None = None
    session: SessionCookie | None = None
    gateway: _Gateway | None = None

    def __post_init__(self) -> None:
        for network in self.ip_allow + self.ip_deny:
            ip_network(network)


@dataclass
class _Bucket:
    updated_at: float
    available: float


class ControlsRuntime:
    """Per-app controls. Install before routing so request bodies are bounded."""

    def __init__(self, config: Controls, *, clock: _Clock = monotonic) -> None:
        self.config = config
        self.sessions = (
            SessionStore(config.session, clock=clock) if config.session else None
        )
        self._clock = clock
        self._windows: dict[tuple[int, str | None], deque[float]] = defaultdict(deque)
        self._buckets: dict[tuple[int, str | None], _Bucket] = {}
        self._lock = Lock()
        self._next_cleanup = 0.0
        self._early_operations = frozenset(
            operation
            for quota in config.quotas
            if quota.before_authentication
            for operation in quota.operations
        )

    def wrap(
        self, app: Starlette, *, formatter: _ErrorFormatter | None = None
    ) -> Starlette:
        app.add_middleware(_BoundsMiddleware, runtime=self, formatter=formatter)
        if cors := self.config.cors:
            app.add_middleware(
                CORSMiddleware,
                allow_origins=cors.origins,
                allow_methods=cors.methods,
                allow_headers=cors.headers,
                expose_headers=cors.expose_headers,
                allow_credentials=cors.credentials,
                max_age=cors.max_age,
            )
        return app

    def client_ip(self, request: Request) -> _Address | None:
        if self.config.proxy is not None:
            return self.config.proxy.client_ip(request)
        return _peer(request)

    async def guard(self, request: Request, operation: str) -> None:
        self._request_bounds(request)
        completed = request.scope.setdefault("state", {}).setdefault(
            "_semblance_security_guards", set()
        )
        marker = (id(self), operation)
        if marker in completed:
            return
        if self.config.ip_allow or self.config.ip_deny:
            ip = self.client_ip(request)
            if (
                ip is None
                or _in_networks(ip, self.config.ip_deny)
                or (self.config.ip_allow and not _in_networks(ip, self.config.ip_allow))
            ):
                raise ControlDenied(403, "ip_not_allowed")
        self._throttle(request, operation, before_authentication=True)
        if self.config.gateway is not None:
            outcome = self.config.gateway(request, operation)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            if outcome is not None:
                raise outcome
        completed.add(marker)

    async def _guard_explicit_operation(self, request: Request) -> None:
        # Login routes can sit outside the resource policy middleware.
        if not self._early_operations:
            return
        path = request.scope["path"]
        root = request.scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        operation = f"{request.method} {path}"
        if operation in self._early_operations:
            await self.guard(request, operation)

    def throttle(
        self,
        request: Request,
        operation: str,
        *,
        subject: str | None = None,
        tenant: str | None = None,
        credential: str | None = None,
    ) -> None:
        self._throttle(
            request,
            operation,
            before_authentication=False,
            subject=subject,
            tenant=tenant,
            credential=credential,
        )

    def _request_bounds(self, request: Request) -> None:
        scope = request.scope
        limits = self.config.limits
        if (
            limits.path_bytes is not None
            and len(scope.get("raw_path") or scope["path"].encode("utf-8"))
            > limits.path_bytes
        ):
            raise ControlDenied(414, "path_too_large")
        if (
            limits.query_bytes is not None
            and len(scope["query_string"]) > limits.query_bytes
        ):
            raise ControlDenied(414, "query_too_large")
        if (
            limits.header_bytes is not None
            and sum(len(key) + len(value) + 4 for key, value in scope["headers"])
            > limits.header_bytes
        ):
            raise ControlDenied(431, "headers_too_large")
        if limits.body_bytes is not None or limits.content_types:
            lengths = request.headers.getlist("content-length")
            if lengths:
                if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                    raise ControlDenied(400, "invalid_content_length")
                if limits.body_bytes is not None:
                    significant = lengths[0].lstrip("0") or "0"
                    maximum = str(limits.body_bytes)
                    if (len(significant), significant) > (len(maximum), maximum):
                        raise ControlDenied(413, "body_too_large")

    def _throttle(
        self,
        request: Request,
        operation: str,
        *,
        before_authentication: bool,
        subject: str | None = None,
        tenant: str | None = None,
        credential: str | None = None,
    ) -> None:
        values = {
            "route": operation,
            "subject": subject,
            "tenant": tenant,
            "credential": credential,
        }
        with self._lock:
            now = self._clock()
            self._cleanup(now)
            for index, quota in enumerate(self.config.quotas):
                if quota.before_authentication != before_authentication or (
                    quota.operations and operation not in quota.operations
                ):
                    continue
                if quota.key == "ip":
                    ip = self.client_ip(request)
                    key_value = str(ip) if ip is not None else None
                else:
                    key_value = values[quota.key]
                retry = self._consume(index, key_value, quota, now)
                if retry is not None:
                    seconds = str(max(1, math.ceil(retry)))
                    headers = (
                        {
                            "Retry-After": seconds,
                            "X-RateLimit-Limit": str(quota.burst or quota.limit),
                            "X-RateLimit-Remaining": "0",
                            "X-RateLimit-Reset-After": seconds,
                        }
                        if quota.response_headers
                        else {}
                    )
                    raise ControlDenied(429, "quota_exceeded", headers)

    def _consume(
        self, index: int, value: str | None, quota: Quota, now: float
    ) -> float | None:
        key = (index, value)
        if quota.burst is not None:
            bucket = self._buckets.setdefault(key, _Bucket(now, float(quota.burst)))
            rate = quota.limit / quota.window
            bucket.available = min(
                quota.burst, bucket.available + (now - bucket.updated_at) * rate
            )
            bucket.updated_at = now
            if bucket.available < 1:
                return (1 - bucket.available) / rate
            bucket.available -= 1
            return None
        window = self._windows[key]
        while window and window[0] <= now - quota.window:
            window.popleft()
        if len(window) >= quota.limit:
            return window[0] + quota.window - now
        window.append(now)
        return None

    def _cleanup(self, now: float) -> None:
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + 60
        self._windows = defaultdict(
            deque,
            {
                key: timestamps
                for key, timestamps in self._windows.items()
                if timestamps
                and timestamps[-1] + self.config.quotas[key[0]].window > now
            },
        )
        self._buckets = {
            key: bucket
            for key, bucket in self._buckets.items()
            if bucket.updated_at
            + (
                (self.config.quotas[key[0]].burst or 0)
                * self.config.quotas[key[0]].window
                / self.config.quotas[key[0]].limit
            )
            > now
        }

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()
            self._buckets.clear()
            self._next_cleanup = 0.0
        if self.sessions is not None:
            self.sessions.reset()


class _BoundsMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        runtime: ControlsRuntime,
        formatter: _ErrorFormatter | None,
    ) -> None:
        self.app = app
        self.runtime = runtime
        self.formatter = formatter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        limit = self.runtime.config.limits.body_bytes
        types = self.runtime.config.limits.content_types
        try:
            self.runtime._request_bounds(request)
            await self.runtime._guard_explicit_operation(request)
            bounded = (
                await self._read_body(request, limit, types)
                if limit is not None or types
                else None
            )
        except ControlDenied as exc:
            response = (
                self.formatter(request, exc)
                if self.formatter is not None
                else JSONResponse(
                    {"detail": exc.reason}, status_code=exc.status, headers=exc.headers
                )
            )
            await response(scope, receive, send)
            return
        if limit is None and not types:
            await self.app(scope, receive, send)
            return
        if bounded is None:
            return

        async def replay() -> Message:
            nonlocal bounded
            if bounded is not None:
                result = bounded
                bounded = None
                return {"type": "http.request", "body": result, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _read_body(
        self, request: Request, limit: int | None, types: tuple[str, ...]
    ) -> bytes | None:
        # Apply a bounded default if only media type checking was requested.
        maximum = limit if limit is not None else 8 * 1024 * 1024
        body = bytearray()
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > maximum:
                raise ControlDenied(413, "body_too_large")
            if not body and chunk and types:
                content_types = request.headers.getlist("content-type")
                if len(content_types) != 1 or (
                    content_types[0].split(";", 1)[0].strip().lower() not in types
                ):
                    raise ControlDenied(415, "unsupported_content_type")
            body.extend(chunk)
            if not message.get("more_body", False):
                return bytes(body)

"""Sign and verify local fixture HTTP requests and webhook deliveries."""

from __future__ import annotations

import inspect
import math
import posixpath
import re
import secrets
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from importlib import import_module
from threading import Lock
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from urllib.parse import quote, quote_from_bytes, unquote_to_bytes, urlsplit

from starlette.requests import Request

from semblance.security_controls import ControlDenied

if TYPE_CHECKING:
    from semblance.security import CredentialEvidence, SecurityRuntime

__all__ = [
    "DeliveryAttempt",
    "HTTPMessageSignatures",
    "SignatureKeys",
    "SigningKey",
    "SigningProof",
    "SigV4",
    "WebhookDelivery",
    "WebhookQueue",
    "WebhookReceipt",
    "WebhookSignatures",
]

_Clock = Callable[[], float]
_Verifier = Callable[
    [Request, "SecurityRuntime"], Awaitable["CredentialEvidence | None"]
]
_DEFAULT_BODY_LIMIT = 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_FIELD_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+")
_AWS_DATE = re.compile(r"[0-9]{8}T[0-9]{6}Z")
_ASCII_INTEGER = re.compile(r"[0-9]{1,15}")


@dataclass(frozen=True)
class SigningKey:
    """A test signing credential with optional activation and expiration."""

    key_id: str
    secret: bytes = field(repr=False)
    not_before: float | None = None
    expires_at: float | None = None
    verification_key: bytes | None = field(default=None, repr=False)
    session_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.key_id) or not self.secret:
            raise ValueError("Signing credentials require a fixture ID and key")
        if any(
            value is not None and not math.isfinite(value)
            for value in (self.not_before, self.expires_at)
        ) or (
            self.not_before is not None
            and self.expires_at is not None
            and self.not_before >= self.expires_at
        ):
            raise ValueError("Signing credential validity window is invalid")

    def active_at(self, instant: float) -> bool:
        return (self.not_before is None or self.not_before <= instant) and (
            self.expires_at is None or instant < self.expires_at
        )


class SignatureKeys:
    """Atomically update fixture key rotation sets."""

    def __init__(self, keys: Sequence[SigningKey]) -> None:
        self._lock = Lock()
        self._keys: dict[str, SigningKey] = {}
        self.replace(keys)

    def replace(self, keys: Sequence[SigningKey]) -> None:
        values = {key.key_id: key for key in keys}
        if len(values) != len(keys):
            raise ValueError("Signing credential fixture IDs must be unique")
        with self._lock:
            self._keys = values

    def active(self, instant: float) -> dict[str, SigningKey]:
        with self._lock:
            return {
                name: key for name, key in self._keys.items() if key.active_at(instant)
            }

    def require(self, key_id: str, instant: float) -> SigningKey:
        try:
            return self.active(instant)[key_id]
        except KeyError:
            raise ValueError("Signing fixture key is unavailable") from None


@dataclass(frozen=True)
class SigningProof:
    """A verified fixture key and the associated signed timestamp."""

    key_id: str
    timestamp: float | None = None


@dataclass
class WebhookReceipt:
    """A verified delivery held while the receiver handles it."""

    proof: SigningProof
    _retry_allowed: bool = field(default=False, init=False, repr=False)

    def allow_retry(self) -> None:
        """Allow a retry on normal exit after a failure safe to repeat."""
        self._retry_allowed = True


@dataclass(frozen=True)
class _ReplayEntry:
    key: bytes
    expires_at: float
    pending: bool
    recovery_tolerance: float = 0.0


class _ReplayCache:
    def __init__(self, capacity: int) -> None:
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("Replay capacity must be positive")
        self.capacity = capacity
        self._seen: dict[bytes, _ReplayEntry] = {}
        self._lock = Lock()

    def remember(
        self,
        value: bytes,
        now: float,
        expires_at: float,
        *,
        pending: bool = False,
        recovery_clock: _Clock | None = None,
    ) -> _ReplayEntry:
        if recovery_clock is not None:
            self._recover(recovery_clock)
        with self._lock:
            self._seen = {
                key: entry
                for key, entry in self._seen.items()
                if entry.pending or entry.recovery_tolerance or entry.expires_at > now
            }
            if value in self._seen:
                raise ControlDenied(409, "duplicate_signature")
            if len(self._seen) >= self.capacity:
                raise ControlDenied(429, "signature_replay_capacity")
            entry = _ReplayEntry(value, expires_at, pending)
            self._seen[value] = entry
            return entry

    def _recover(self, clock: _Clock) -> None:
        # Take the snapshot before reading the clock so each entry has already
        # finished. Read outside the lock because the clock is caller-provided.
        with self._lock:
            entries = tuple(
                entry for entry in self._seen.values() if entry.recovery_tolerance
            )
        if not entries:
            return
        try:
            recovered_at = clock()
        except Exception:
            return
        with self._lock:
            for entry in entries:
                if self._seen.get(entry.key) is entry:
                    self._seen[entry.key] = _ReplayEntry(
                        entry.key,
                        max(entry.expires_at, recovered_at + entry.recovery_tolerance),
                        False,
                    )

    def finish(
        self,
        entry: _ReplayEntry,
        *,
        retry: bool,
        completed_at: float | None,
        tolerance: float,
    ) -> None:
        with self._lock:
            if self._seen.get(entry.key) is not entry:
                return
            if retry:
                del self._seen[entry.key]
            elif completed_at is None:
                self._seen[entry.key] = _ReplayEntry(
                    entry.key, entry.expires_at, False, recovery_tolerance=tolerance
                )
            else:
                self._seen[entry.key] = _ReplayEntry(
                    entry.key, max(entry.expires_at, completed_at + tolerance), False
                )

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()


class _RequestVerifier(Protocol):
    async def verify_request(self, request: Request) -> SigningProof: ...


def _credential(verifier: _RequestVerifier, principals: Mapping[str, str]) -> _Verifier:
    subjects = dict(principals)

    async def resolve(
        request: Request, runtime: SecurityRuntime
    ) -> CredentialEvidence | None:
        from semblance.security import CredentialEvidence

        proof = await verifier.verify_request(request)
        subject = subjects.get(proof.key_id)
        return CredentialEvidence(subject, proof.key_id) if subject else None

    return resolve


def _require_limits(max_body_bytes: int, tolerance: float) -> None:
    if (
        type(max_body_bytes) is not int
        or max_body_bytes < 0
        or isinstance(tolerance, bool)
        or not math.isfinite(tolerance)
        or tolerance <= 0
    ):
        raise ValueError(
            "Signatures require a nonnegative body limit and positive tolerance"
        )


def _bounded(body: bytes, max_bytes: int) -> None:
    if len(body) > max_bytes:
        raise ControlDenied(413, "signature_body_too_large")


async def _request_bytes(request: Request, max_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise ControlDenied(413, "signature_body_too_large")
        body.extend(chunk)
    # This is the same cache used by Starlette Request.body(). Leaving the body
    # cached preserves it for FastAPI or a middleware that replays the request.
    result = bytes(body)
    request._body = result
    return result


def _single(headers: Mapping[str, str], name: str) -> str | None:
    values = [value for key, value in headers.items() if key.lower() == name]
    if len(values) > 1:
        raise ControlDenied(401, "ambiguous_signature_header")
    return values[0] if values else None


def _invalid_signature() -> ControlDenied:
    return ControlDenied(401, "invalid_signature")


class WebhookSignatures:
    """Verify and sign GitHub, Stripe, or generic timestamped HMAC fixtures."""

    def __init__(
        self,
        keys: SignatureKeys,
        *,
        profile: Literal["github", "stripe", "hmac"] = "hmac",
        tolerance: float = 300,
        max_body_bytes: int = _DEFAULT_BODY_LIMIT,
        reject_replays: bool = True,
        replay_capacity: int = 4096,
        clock: _Clock = time,
    ) -> None:
        _require_limits(max_body_bytes, tolerance)
        if profile not in ("github", "stripe", "hmac"):
            raise ValueError("Unknown webhook signature profile")
        self.keys = keys
        self.profile = profile
        self.tolerance = tolerance
        self.max_body_bytes = max_body_bytes
        self.clock = clock
        self._replays = _ReplayCache(replay_capacity) if reject_replays else None

    @property
    def signature_header(self) -> str:
        if self.profile == "github":
            return "x-hub-signature-256"
        if self.profile == "stripe":
            return "stripe-signature"
        return "x-semblance-signature"

    def headers(
        self, body: bytes, key_id: str, *, delivery_id: str | None = None
    ) -> dict[str, str]:
        """Sign exact body bytes with a test key and return fixture headers."""
        _bounded(body, self.max_body_bytes)
        now = self.clock()
        key = self.keys.require(key_id, now)
        timestamp = str(int(now))
        headers: dict[str, str] = {}
        if self.profile == "github":
            headers[self.signature_header] = (
                "sha256=" + digest(key.secret, body, "sha256").hex()
            )
            if delivery_id:
                headers["x-github-delivery"] = delivery_id
        elif self.profile == "stripe":
            signed = timestamp.encode("ascii") + b"." + body
            signature = digest(key.secret, signed, "sha256").hex()
            headers[self.signature_header] = f"t={timestamp},v1={signature}"
        else:
            delivery_id = delivery_id or secrets.token_urlsafe(16)
            if not _NAME.fullmatch(delivery_id):
                raise ValueError("Invalid webhook delivery ID")
            signed = self._generic_envelope(timestamp, key_id, delivery_id, body)
            signature = digest(key.secret, signed, "sha256").hex()
            headers[self.signature_header] = f"t={timestamp},k={key_id},v1={signature}"
            headers["x-semblance-delivery"] = delivery_id
        return headers

    def verify(self, body: bytes, headers: Mapping[str, str]) -> SigningProof:
        """Verify raw bytes before decoding, with optional duplicate detection."""
        proof, _ = self._verify(body, headers, pending=False)
        return proof

    @contextmanager
    def delivery(
        self, body: bytes, headers: Mapping[str, str]
    ) -> Iterator[WebhookReceipt]:
        """Hold a verified delivery while the receiver handles it."""
        proof, entry = self._verify(body, headers, pending=True)
        receipt = WebhookReceipt(proof)
        retry = False
        try:
            yield receipt
            retry = receipt._retry_allowed
        finally:
            if self._replays is not None and entry is not None:
                completed_at = None
                try:
                    if not retry:
                        completed_at = self.clock()
                except Exception:
                    # Start the retention window at the next usable clock reading.
                    pass
                finally:
                    self._replays.finish(
                        entry,
                        retry=retry,
                        completed_at=completed_at,
                        tolerance=self.tolerance,
                    )

    def _verify(
        self, body: bytes, headers: Mapping[str, str], *, pending: bool
    ) -> tuple[SigningProof, _ReplayEntry | None]:
        _bounded(body, self.max_body_bytes)
        signature = _single(headers, self.signature_header)
        if signature is None:
            raise _invalid_signature()
        now = self.clock()
        active = self.keys.active(now)
        timestamp: float | None = None
        timestamp_text = ""
        delivery_id: str | None = None
        expected_key: str | None = None
        values: tuple[str, ...]
        if self.profile == "github":
            if not signature.startswith("sha256="):
                raise _invalid_signature()
            values = (signature.removeprefix("sha256="),)
            signed = body
        else:
            parts: dict[str, list[str]] = {}
            for entry in signature.split(","):
                name, equals, value = entry.strip().partition("=")
                if not equals:
                    raise _invalid_signature()
                parts.setdefault(name, []).append(value)
            times = parts.get("t", ())
            values = tuple(parts.get("v1", ()))
            if len(times) != 1 or not _ASCII_INTEGER.fullmatch(times[0]):
                raise _invalid_signature()
            timestamp_text = times[0]
            timestamp = float(timestamp_text)
            if abs(now - timestamp) >= self.tolerance:
                raise ControlDenied(401, "signature_timestamp_outside_window")
            if self.profile == "stripe":
                signed = timestamp_text.encode("ascii") + b"." + body
            else:
                ids = parts.get("k", ())
                delivery_id = _single(headers, "x-semblance-delivery")
                if (
                    len(ids) != 1
                    or len(values) != 1
                    or not _NAME.fullmatch(ids[0])
                    or not delivery_id
                    or not _NAME.fullmatch(delivery_id)
                ):
                    raise _invalid_signature()
                expected_key = ids[0]
                signed = self._generic_envelope(
                    timestamp_text, expected_key, delivery_id, body
                )
        if not values or not all(_HEX_DIGEST.fullmatch(value) for value in values):
            raise _invalid_signature()
        for key in active.values():
            if expected_key is not None and key.key_id != expected_key:
                continue
            expected = digest(key.secret, signed, "sha256").hex()
            if any(compare_digest(expected, value) for value in values):
                reservation = None
                if self._replays is not None:
                    # GitHub's delivery ID is not covered by its signature.
                    replay_key = sha256(
                        body if delivery_id is None else delivery_id.encode("ascii")
                    ).digest()
                    replay_until = max(now, timestamp or now) + self.tolerance
                    reservation = self._replays.remember(
                        replay_key,
                        now,
                        replay_until,
                        pending=pending,
                        recovery_clock=self.clock,
                    )
                return SigningProof(key.key_id, timestamp), reservation
        raise _invalid_signature()

    @staticmethod
    def _generic_envelope(
        timestamp: str, key_id: str, delivery_id: str, body: bytes
    ) -> bytes:
        return f"{timestamp}.{key_id}.{delivery_id}.".encode("ascii") + body

    async def verify_request(self, request: Request) -> SigningProof:
        body, headers = await self._request_input(request)
        return self.verify(body, headers)

    @asynccontextmanager
    async def delivery_request(self, request: Request) -> AsyncIterator[WebhookReceipt]:
        """Hold a verified request, keeping its bounded raw body available."""
        body, headers = await self._request_input(request)
        with self.delivery(body, headers) as receipt:
            yield receipt

    async def _request_input(self, request: Request) -> tuple[bytes, dict[str, str]]:
        names = (self.signature_header, "x-semblance-delivery")
        headers: dict[str, str] = {}
        for name in names:
            values = request.headers.getlist(name)
            if len(values) > 1:
                raise ControlDenied(401, "ambiguous_signature_header")
            if values:
                headers[name] = values[0]
        return await _request_bytes(request, self.max_body_bytes), headers

    def credential(self, principals: Mapping[str, str]) -> _Verifier:
        return _credential(self, principals)

    def reset(self) -> None:
        if self._replays is not None:
            self._replays.reset()


class HTTPMessageSignatures:
    """RFC 9421 using fixture keys and the optional signatures extra."""

    _ALGORITHMS = {
        "hmac-sha256": "HMAC_SHA256",
        "ed25519": "ED25519",
        "ecdsa-p256-sha256": "ECDSA_P256_SHA256",
        "rsa-pss-sha512": "RSA_PSS_SHA512",
        "rsa-v1_5-sha256": "RSA_V1_5_SHA256",
    }
    _COVERAGE = ("@method", "@authority", "@target-uri")

    def __init__(
        self,
        keys: SignatureKeys,
        *,
        algorithm: str = "hmac-sha256",
        tolerance: float = 300,
        max_body_bytes: int = _DEFAULT_BODY_LIMIT,
        reject_replays: bool = True,
        replay_capacity: int = 4096,
        covered_headers: Sequence[str] = (),
        clock: _Clock = time,
    ) -> None:
        _require_limits(max_body_bytes, tolerance)
        if algorithm not in self._ALGORITHMS:
            raise ValueError("Unknown HTTP Message Signatures algorithm")
        if len(set(covered_headers)) != len(covered_headers) or any(
            not _FIELD_NAME.fullmatch(name)
            or name in {"signature", "signature-input", "content-digest"}
            for name in covered_headers
        ):
            raise ValueError("Invalid HTTP Message Signatures covered headers")
        try:
            self._library = import_module("http_message_signatures")
            algorithms = import_module("http_message_signatures.algorithms")
        except ImportError:
            raise RuntimeError(
                "Install HTTP Message Signatures with pip install 'semblance[signatures]'"
            ) from None
        self.keys = keys
        self.algorithm = getattr(algorithms, self._ALGORITHMS[algorithm])
        self.tolerance = tolerance
        self.max_body_bytes = max_body_bytes
        self.clock = clock
        self.coverage = self._COVERAGE + tuple(covered_headers)
        self._replays = _ReplayCache(replay_capacity) if reject_replays else None

    def sign(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        key_id: str,
    ) -> dict[str, str]:
        _bounded(body, self.max_body_bytes)
        import_map = self._library
        message = SimpleNamespace(
            method=method.upper(),
            url=url,
            headers={key.lower(): value for key, value in headers.items()},
        )
        now = self.clock()
        key = self.keys.require(key_id, now)
        signer = import_map.HTTPMessageSigner(
            signature_algorithm=self.algorithm,
            key_resolver=import_map.MappingKeyResolver(
                public_keys={}, private_keys={key_id: key.secret}
            ),
        )
        signer.sign(
            message,
            key_id=key_id,
            created=datetime.fromtimestamp(now, UTC),
            expires=datetime.fromtimestamp(now + self.tolerance, UTC),
            nonce=secrets.token_urlsafe(24) if self._replays is not None else None,
            covered_component_ids=self.coverage,
            body=body,
        )
        return cast(dict[str, str], message.headers).copy()

    async def verify_request(self, request: Request) -> SigningProof:
        url = str(request.url)
        raw_path = request.scope.get("raw_path")
        if raw_path is not None:
            try:
                url = urlsplit(url)._replace(path=raw_path.decode("ascii")).geturl()
            except (UnicodeDecodeError, ValueError):
                raise _invalid_signature() from None
        return self.verify(
            request.method,
            url,
            tuple(request.headers.items()),
            await _request_bytes(request, self.max_body_bytes),
        )

    def verify(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | Sequence[tuple[str, str]],
        body: bytes,
    ) -> SigningProof:
        _bounded(body, self.max_body_bytes)
        import_map = self._library
        now = self.clock()
        tolerance = self.tolerance
        pairs = tuple(headers.items()) if isinstance(headers, Mapping) else headers
        normalized: dict[str, str] = {}
        for name, value in pairs:
            lower = name.lower()
            if lower in normalized and (
                lower in self.coverage
                or lower in {"host", "signature", "signature-input", "content-digest"}
            ):
                raise ControlDenied(401, "ambiguous_signature_header")
            normalized[lower] = value
        base = import_map.HTTPMessageVerifier

        class ClockedVerifier(base):  # type: ignore[misc, valid-type]
            def validate_created_and_expires(
                self, sig_input: Any, max_age: timedelta | None = None
            ) -> None:
                created, expires = (
                    sig_input.params.get("created"),
                    sig_input.params.get("expires"),
                )
                if (
                    type(created) is not int
                    or abs(now - created) > tolerance
                    or (
                        expires is not None
                        and (type(expires) is not int or expires <= now)
                    )
                ):
                    raise import_map.InvalidSignature(
                        "Signature is outside the fixture time window"
                    )

        verifier = ClockedVerifier(
            signature_algorithm=self.algorithm,
            key_resolver=import_map.MappingKeyResolver(
                public_keys={
                    key_id: key.verification_key or key.secret
                    for key_id, key in self.keys.active(now).items()
                },
                private_keys={},
            ),
        )
        message = SimpleNamespace(method=method.upper(), url=url, headers=normalized)
        try:
            results = verifier.verify(
                message, require_components=self.coverage, body=body
            )
            if len(results) != 1:
                raise _invalid_signature()
            result = results[0]
        except (import_map.HTTPMessageSignaturesException, ValueError, TypeError):
            raise _invalid_signature() from None
        key_id = str(result.parameters["keyid"])
        if self._replays is not None:
            nonce = result.parameters.get("nonce")
            if not isinstance(nonce, str) or not _NAME.fullmatch(nonce):
                raise _invalid_signature()
            nonce_key = sha256(f"{key_id}.{nonce}".encode("ascii")).digest()
            self._replays.remember(nonce_key, now, now + self.tolerance * 2)
        return SigningProof(key_id, float(result.parameters["created"]))

    def credential(self, principals: Mapping[str, str]) -> _Verifier:
        return _credential(self, principals)

    def reset(self) -> None:
        if self._replays is not None:
            self._replays.reset()


_SIGV4_AUTH = re.compile(
    r"AWS4-HMAC-SHA256 Credential=([A-Za-z0-9_-]{1,128})/"
    r"([0-9]{8})/([a-z0-9-]+)/([a-z0-9-]+)/aws4_request,\s*"
    r"SignedHeaders=([a-z0-9_;-]+),\s*Signature=([0-9a-f]{64})"
)


class SigV4:
    """Standard AWS header-based SigV4 for fixture credentials and full bodies."""

    def __init__(
        self,
        keys: SignatureKeys,
        *,
        region: str,
        service: str,
        clock: _Clock = time,
        tolerance: float = 300,
        max_body_bytes: int = _DEFAULT_BODY_LIMIT,
    ) -> None:
        _require_limits(max_body_bytes, tolerance)
        if not all(re.fullmatch(r"[a-z0-9-]+", part) for part in (region, service)):
            raise ValueError("Invalid AWS fixture region or service")
        self.keys = keys
        self.region = region
        self.service = service
        self.clock = clock
        self.tolerance = tolerance
        self.max_body_bytes = max_body_bytes

    def sign(
        self,
        method: str,
        raw_path: str,
        raw_query: str,
        headers: Mapping[str, str],
        body: bytes,
        key_id: str,
    ) -> dict[str, str]:
        _bounded(body, self.max_body_bytes)
        now = self.clock()
        key = self.keys.require(key_id, now)
        normalized = self._headers(tuple(headers.items()))
        if "host" not in normalized:
            raise ValueError("SigV4 signing requires a Host header")
        normalized.pop("authorization", None)
        normalized["x-amz-date"] = datetime.fromtimestamp(now, UTC).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        if self.service == "s3" or "x-amz-content-sha256" in normalized:
            normalized["x-amz-content-sha256"] = sha256(body).hexdigest()
        if key.session_token is not None:
            normalized["x-amz-security-token"] = key.session_token
        else:
            normalized.pop("x-amz-security-token", None)
        signed = sorted(normalized)
        date = normalized["x-amz-date"][:8]
        scope = f"{date}/{self.region}/{self.service}/aws4_request"
        signature = self._signature(
            method, raw_path, raw_query, normalized, body, signed, scope, key
        )
        normalized["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={key.key_id}/{scope}, "
            f"SignedHeaders={';'.join(signed)}, Signature={signature}"
        )
        return normalized

    def verify(
        self,
        method: str,
        raw_path: str,
        raw_query: str,
        headers: Mapping[str, str] | Sequence[tuple[str, str]],
        body: bytes,
    ) -> SigningProof:
        _bounded(body, self.max_body_bytes)
        normalized = self._headers(
            tuple(headers.items()) if isinstance(headers, Mapping) else headers
        )
        match = _SIGV4_AUTH.fullmatch(normalized.get("authorization", ""))
        if match is None:
            raise _invalid_signature()
        key_id, request_date, region, service, signed_text, signature = match.groups()
        signed = signed_text.split(";")
        if (
            region != self.region
            or service != self.service
            or sorted(set(signed)) != signed
            or any(name not in normalized for name in signed)
            or not {"host", "x-amz-date"}.issubset(signed)
            or "authorization" in signed
            or not {
                name
                for name in normalized
                if name.startswith("x-amz-") and name != "x-amz-content-sha256"
            }.issubset(signed)
        ):
            raise _invalid_signature()
        date_text = normalized["x-amz-date"]
        if not _AWS_DATE.fullmatch(date_text) or date_text[:8] != request_date:
            raise _invalid_signature()
        try:
            timestamp = (
                datetime.strptime(date_text, "%Y%m%dT%H%M%SZ")
                .replace(tzinfo=UTC)
                .timestamp()
            )
        except ValueError:
            raise _invalid_signature() from None
        now = self.clock()
        if abs(now - timestamp) > self.tolerance:
            raise ControlDenied(401, "signature_timestamp_outside_window")
        key = self.keys.active(now).get(key_id)
        if key is None:
            raise _invalid_signature()
        supplied_token = normalized.get("x-amz-security-token")
        if not compare_digest(
            (supplied_token or "").encode(), (key.session_token or "").encode()
        ):
            raise _invalid_signature()
        content_hash = normalized.get("x-amz-content-sha256")
        if content_hash is not None and (
            not _HEX_DIGEST.fullmatch(content_hash)
            or content_hash != sha256(body).hexdigest()
        ):
            raise _invalid_signature()
        scope = f"{request_date}/{region}/{service}/aws4_request"
        expected = self._signature(
            method, raw_path, raw_query, normalized, body, signed, scope, key
        )
        if not compare_digest(expected, signature):
            raise _invalid_signature()
        return SigningProof(key.key_id, timestamp)

    async def verify_request(self, request: Request) -> SigningProof:
        path = request.scope.get("raw_path") or quote(request.url.path).encode("ascii")
        try:
            raw_path = path.decode("ascii")
            raw_query = request.scope["query_string"].decode("ascii")
        except UnicodeDecodeError:
            raise _invalid_signature() from None
        return self.verify(
            request.method,
            raw_path,
            raw_query,
            tuple(request.headers.items()),
            await _request_bytes(request, self.max_body_bytes),
        )

    def credential(self, principals: Mapping[str, str]) -> _Verifier:
        return _credential(self, principals)

    @staticmethod
    def _headers(pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
        result: dict[str, str] = {}
        for name, value in pairs:
            name = name.lower()
            if name in result and (
                name in {"host", "authorization"} or name.startswith("x-amz-")
            ):
                raise ControlDenied(401, "ambiguous_signature_header")
            normalized = " ".join(value.split())
            result[name] = (
                f"{result[name]},{normalized}" if name in result else normalized
            )
        return result

    def _canonical_path(self, raw_path: str) -> str:
        path = raw_path or "/"
        if not path.startswith("/"):
            raise _invalid_signature()
        if self.service == "s3":
            return quote(path, safe="/~%")
        clean = "/" + posixpath.normpath(path).lstrip("/")
        if path.endswith("/") and clean != "/":
            clean += "/"
        return quote(clean, safe="/~")

    @staticmethod
    def _canonical_query(raw_query: str) -> str:
        pairs: list[tuple[str, str]] = []
        for pair in raw_query.split("&") if raw_query else ():
            name, _, value = pair.partition("=")
            pairs.append(
                (
                    quote_from_bytes(unquote_to_bytes(name), safe="~"),
                    quote_from_bytes(unquote_to_bytes(value), safe="~"),
                )
            )
        return "&".join(f"{name}={value}" for name, value in sorted(pairs))

    def _signature(
        self,
        method: str,
        raw_path: str,
        raw_query: str,
        headers: Mapping[str, str],
        body: bytes,
        signed: Sequence[str],
        scope: str,
        key: SigningKey,
    ) -> str:
        canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in signed)
        canonical = "\n".join(
            (
                method.upper(),
                self._canonical_path(raw_path),
                self._canonical_query(raw_query),
                canonical_headers,
                ";".join(signed),
                sha256(body).hexdigest(),
            )
        )
        signing_text = "\n".join(
            (
                "AWS4-HMAC-SHA256",
                headers["x-amz-date"],
                scope,
                sha256(canonical.encode()).hexdigest(),
            )
        )
        key_bytes = b"AWS4" + key.secret
        for part in scope.split("/"):
            key_bytes = digest(key_bytes, part.encode("ascii"), "sha256")
        return digest(key_bytes, signing_text.encode(), "sha256").hex()


@dataclass(frozen=True)
class WebhookDelivery:
    """One scheduled fixture delivery and its immutable payload."""

    id: str
    body: bytes = field(repr=False)
    due_at: float
    attempt: int = 1


@dataclass(frozen=True)
class DeliveryAttempt:
    """The sanitized result of one delivery attempt."""

    id: str
    attempt: int
    at: float
    status: int | None
    retry_at: float | None


_Deliver = Callable[[WebhookDelivery, Mapping[str, str]], int | Awaitable[int]]


class WebhookQueue:
    """Schedule signed fixture deliveries and retry through a caller-provided transport."""

    def __init__(
        self,
        signatures: WebhookSignatures,
        key_id: str,
        *,
        retry_delays: Sequence[float] = (1, 5, 30),
        clock: _Clock = time,
        capacity: int = 1024,
    ) -> None:
        if (
            any(not math.isfinite(delay) or delay < 0 for delay in retry_delays)
            or type(capacity) is not int
            or capacity <= 0
            or not _NAME.fullmatch(key_id)
        ):
            raise ValueError("Invalid fixture delivery queue settings")
        self.signatures = signatures
        self.key_id = key_id
        self.retry_delays = tuple(retry_delays)
        self.clock = clock
        self.capacity = capacity
        self._queue: list[WebhookDelivery] = []
        self._history: list[DeliveryAttempt] = []
        self._active = 0
        self._generation = 0
        self._lock = Lock()

    def schedule(
        self, body: bytes, *, delay: float = 0, delivery_id: str | None = None
    ) -> str:
        _bounded(body, self.signatures.max_body_bytes)
        identifier = delivery_id or secrets.token_urlsafe(16)
        if not _NAME.fullmatch(identifier) or not math.isfinite(delay) or delay < 0:
            raise ValueError("Invalid fixture webhook delivery")
        with self._lock:
            if len(self._queue) + self._active >= self.capacity:
                raise ValueError("Fixture webhook queue is full")
            self._queue.append(WebhookDelivery(identifier, body, self.clock() + delay))
        return identifier

    @property
    def history(self) -> tuple[DeliveryAttempt, ...]:
        with self._lock:
            return tuple(self._history)

    async def deliver_next(self, deliver: _Deliver) -> DeliveryAttempt | None:
        """Send one due delivery and schedule its next retry on failure."""
        with self._lock:
            due = min(self._queue, key=lambda item: item.due_at, default=None)
            now = self.clock()
            if due is None or due.due_at > now:
                return None
            self._queue.remove(due)
            self._active += 1
            generation = self._generation
        try:
            status: int | None = None
            try:
                headers = self.signatures.headers(
                    due.body, self.key_id, delivery_id=due.id
                )
                outcome = deliver(due, headers)
                received = await outcome if inspect.isawaitable(outcome) else outcome
                if type(received) is int and 100 <= received <= 599:
                    status = received
            except (OSError, TimeoutError):
                pass
            attempt_index = due.attempt - 1
            retry_at = None
            if (status is None or not 200 <= status < 300) and attempt_index < len(
                self.retry_delays
            ):
                retry_at = self.clock() + self.retry_delays[attempt_index]
            result = DeliveryAttempt(due.id, due.attempt, now, status, retry_at)
            with self._lock:
                if self._generation == generation:
                    if retry_at is not None:
                        self._queue.append(
                            WebhookDelivery(due.id, due.body, retry_at, due.attempt + 1)
                        )
                    self._history.append(result)
                    if len(self._history) > self.capacity:
                        del self._history[0]
            return result
        except BaseException:
            with self._lock:
                if self._generation == generation:
                    self._queue.append(due)
            raise
        finally:
            with self._lock:
                self._active -= 1

    def reset(self) -> None:
        with self._lock:
            self._generation += 1
            self._queue.clear()
            self._history.clear()

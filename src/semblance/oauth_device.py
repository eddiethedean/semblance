"""Local device authorization grant state."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass, field
from threading import Lock

from semblance.oauth import DEVICE_GRANT as DEVICE_GRANT
from semblance.oauth import AuthenticatedClient, OAuthEngine, OAuthError, TokenSet
from semblance.oauth_login import OAuthLoginConfig

__all__ = ["OAuthDeviceConfig"]

_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXYZ23456789"


@dataclass(frozen=True)
class OAuthDeviceConfig:
    """Enable a local RFC 8628 flow and optional confirmation on token exchange."""

    authorization_path: str = "/oauth/device/authorize"
    verification_path: str = "/oauth/device/verify"
    confirmation_required: bool = False
    allowed_client_ids: tuple[str, ...] = ()
    expires_in: int = 600
    interval: int = 5
    max_pending: int = 1024

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value <= 0
            for value in (self.expires_in, self.interval, self.max_pending)
        ):
            raise ValueError(
                "Device authorization lifetimes and limits must be positive"
            )
        if self.interval >= self.expires_in:
            raise ValueError("Device polling interval must be shorter than its expiry")
        if any(not client_id for client_id in self.allowed_client_ids):
            raise ValueError("Device authorization requires nonempty client IDs")

    def _check_client(self, client_id: str) -> None:
        if self.allowed_client_ids and client_id not in self.allowed_client_ids:
            raise OAuthError(
                "unauthorized_client", "Client is not enabled for device authorization."
            )


def _human_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))


def _normalize_code(code: str) -> str:
    return code.strip().replace("-", "").upper()


def display_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


@dataclass
class _DeviceGrant:
    client: AuthenticatedClient = field(repr=False)
    code: str = field(repr=False)
    user_code: str
    scopes: tuple[str, ...]
    expires_at: float
    interval: int
    generation: int
    next_poll: float | None = None
    subject: str | None = None
    confirmation: str | None = field(default=None, repr=False)
    denied: bool = False
    failed_attempts: int = 0
    failed_confirmations: int = 0


class DeviceStore:
    """Bounded per-router device authorization state."""

    def __init__(self, config: OAuthDeviceConfig, engine: OAuthEngine) -> None:
        self.config = config
        self.engine = engine
        self._by_device: dict[str, _DeviceGrant] = {}
        self._by_user_code: dict[str, _DeviceGrant] = {}
        self._lock = Lock()

    def _remove(self, grant: _DeviceGrant) -> None:
        self._by_device.pop(grant.code, None)
        if self._by_user_code.get(grant.user_code) is grant:
            del self._by_user_code[grant.user_code]

    def _check_client(self, client: AuthenticatedClient) -> None:
        registration = self.engine._require_device_client(client)
        self.config._check_client(registration.client_id)

    def start(
        self, client: AuthenticatedClient, requested: tuple[str, ...]
    ) -> tuple[str, str]:
        self._check_client(client)
        scopes = self.engine.device_scopes(client, requested)
        with self._lock:
            now = self.engine.now()
            generation = self.engine._current_generation()
            for grant in tuple(self._by_device.values()):
                if grant.expires_at <= now or grant.generation != generation:
                    self._remove(grant)
            if len(self._by_device) >= self.config.max_pending:
                raise OAuthError(
                    "temporarily_unavailable", "Too many pending device grants."
                )
            user_code = _human_code()
            while user_code in self._by_user_code:
                user_code = _human_code()
            code = secrets.token_urlsafe(32)
            grant = _DeviceGrant(
                client,
                code,
                user_code,
                scopes,
                now + self.config.expires_in,
                self.config.interval,
                generation,
            )
            self._by_device[code] = grant
            self._by_user_code[user_code] = grant
            return code, display_code(user_code)

    def approve(
        self,
        user_code: str,
        decision: str,
        subject: str,
        password: str,
        login: OAuthLoginConfig,
    ) -> str | None:
        with self._lock:
            grant = self._by_user_code.get(_normalize_code(user_code))
            if (
                grant is None
                or grant.expires_at <= self.engine.now()
                or grant.generation != self.engine._current_generation()
            ):
                raise OAuthError(
                    "expired_token", "Device authorization is invalid or expired."
                )
            try:
                authenticated = login.authenticate(subject, password)
            except OAuthError:
                grant.failed_attempts += 1
                if grant.failed_attempts >= login.max_attempts:
                    grant.denied = True
                    self._by_user_code.pop(grant.user_code, None)
                raise
            self._by_user_code.pop(grant.user_code, None)
            if decision == "deny":
                grant.denied = True
                return None
            grant.subject = authenticated
            if self.config.confirmation_required:
                grant.confirmation = _human_code()
                return display_code(grant.confirmation)
            return None

    def poll(
        self, client: AuthenticatedClient, code: str, confirmation_code: str
    ) -> TokenSet:
        self._check_client(client)
        with self._lock:
            now = self.engine.now()
            grant = self._by_device.get(code)
            if grant is None or grant.client is not client:
                raise OAuthError("invalid_grant", "Device authorization is invalid.")
            if grant.generation != self.engine._current_generation():
                self._remove(grant)
                raise OAuthError("invalid_grant", "Device authorization is invalid.")
            if grant.expires_at <= now:
                self._remove(grant)
                raise OAuthError("expired_token", "Device authorization has expired.")
            if grant.denied:
                self._remove(grant)
                raise OAuthError("access_denied", "Device authorization was denied.")
            # After approval, a manual code submission can be exchanged immediately.
            manual_confirmation = grant.confirmation is not None and bool(
                confirmation_code.strip()
            )
            if not manual_confirmation:
                if grant.next_poll is not None and now < grant.next_poll:
                    grant.interval += 5
                    grant.next_poll = now + grant.interval
                    raise OAuthError("slow_down", "Poll at the advertised interval.")
                grant.next_poll = now + grant.interval
            if grant.subject is None:
                raise OAuthError(
                    "authorization_pending", "Device authorization is pending."
                )
            if grant.confirmation is not None and not hmac.compare_digest(
                grant.confirmation.encode(), _normalize_code(confirmation_code).encode()
            ):
                if manual_confirmation:
                    grant.failed_confirmations += 1
                    if grant.failed_confirmations >= 3:
                        self._remove(grant)
                raise OAuthError("invalid_request", "Invalid confirmation code")
            tokens = self.engine.issue_device_token(
                client,
                subject=grant.subject,
                scopes=grant.scopes,
                generation=grant.generation,
            )
            self._remove(grant)
            return tokens

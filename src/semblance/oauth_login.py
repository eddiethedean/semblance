"""Fixture user authentication for the local OAuth authorization server."""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from html import escape
from typing import Literal

from semblance.oauth import OAuthError

__all__ = ["OAuthLoginConfig", "OAuthTestUser"]


@dataclass(frozen=True)
class OAuthTestUser:
    """A fixture subject and optional credential used only by the local issuer."""

    subject: str
    password: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.subject, str)
            or not self.subject.strip()
            or (
                self.password is not None
                and (not isinstance(self.password, str) or not self.password)
            )
        ):
            raise ValueError(
                "Fixture users need a subject and a nonempty password if set"
            )


@dataclass(frozen=True)
class OAuthLoginConfig:
    """Require fixture credentials or explicit fixture-user selection."""

    users: tuple[OAuthTestUser, ...]
    mode: Literal["credentials", "picker"] = "credentials"
    max_attempts: int = 5

    def __post_init__(self) -> None:
        if self.mode not in {"credentials", "picker"}:
            raise ValueError("OAuth fixture login mode must be credentials or picker")
        if not self.users or len({user.subject for user in self.users}) != len(
            self.users
        ):
            raise ValueError("OAuth fixture login requires unique test users")
        if self.mode == "credentials" and any(
            user.password is None for user in self.users
        ):
            raise ValueError(
                "OAuth fixture login requires passwords in credentials mode"
            )
        if type(self.max_attempts) is not int or self.max_attempts <= 0:
            raise ValueError("OAuth fixture login attempts must be positive")

    def authenticate(self, subject: str, password: str) -> str:
        """Return the verified fixture subject for a form submission."""
        user = next((user for user in self.users if user.subject == subject), None)
        if self.mode == "picker":
            if user is not None and not password:
                return user.subject
        else:
            expected = user.password if user and user.password is not None else ""
            matches = hmac.compare_digest(expected.encode(), password.encode())
            if matches and user is not None:
                return user.subject
        raise OAuthError("access_denied", "Fixture sign-in failed.")

    def _fields(self) -> str:
        if self.mode == "picker":
            options = "".join(
                f'<option value="{escape(user.subject, quote=True)}">'
                f"{escape(user.subject)}</option>"
                for user in self.users
            )
            return f'<label>Test user <select name="subject">{options}</select></label>'
        return (
            '<label>Test username <input name="subject" autocomplete="username" required></label>'
            '<label>Test password <input type="password" name="password" '
            'autocomplete="current-password" required></label>'
        )

"""Shared wire parsing for built-in Basic and Bearer resource credentials."""

import re

_SCHEME = re.compile(r"[A-Za-z]+(?=\s|$)")
_CREDENTIAL = re.compile(r" +([A-Za-z0-9._~+/-]+=*)")


def authorization_credential(value: str, expected_scheme: str) -> str | None:
    """Return None for another scheme or an empty string for a malformed credential."""
    field = value.strip(" \t")
    scheme = _SCHEME.match(field)
    if scheme is None or scheme.group().lower() != expected_scheme:
        return None
    credential = _CREDENTIAL.fullmatch(field, scheme.end())
    return credential.group(1) if credential else ""


def read_bearer_token(values: list[str]) -> str | None:
    """Read a single Bearer credential for legacy auth, or raise on malformed input."""
    if not values:
        return None
    if len(values) == 1:
        field = values[0].strip(" \t")
        if not field:
            return None
        token = authorization_credential(field, "bearer")
        if token:
            return token
    raise ValueError("Invalid Authorization header")

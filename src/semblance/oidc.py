"""Optional RS256 tokens and public keys for a local OpenID Connect issuer."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from importlib import import_module
from threading import Lock
from time import time
from typing import Any, cast
from urllib.parse import urlsplit

__all__ = ["OIDCProvider"]


class OIDCProvider:
    """Issue and verify local signed tokens with an explicitly configured issuer."""

    def __init__(
        self,
        issuer: str,
        audience: str,
        *,
        clock: Callable[[], float] = time,
    ) -> None:
        parsed = urlsplit(issuer)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or issuer.endswith("/")
            or not audience
        ):
            raise ValueError("OIDC requires an absolute issuer URL and an audience")
        try:
            jwt = import_module("jwt")
            rsa = import_module("cryptography.hazmat.primitives.asymmetric.rsa")
            if not hasattr(jwt, "PyJWK"):
                raise ImportError("PyJWT required")
        except ImportError as exc:
            raise RuntimeError(
                "Install OIDC dependencies with pip install 'semblance[oidc]'."
            ) from exc
        self.issuer = issuer
        self.audience = audience
        self._jwt = jwt
        self._rsa = rsa
        self._clock = clock
        self._lock = Lock()
        self._public: dict[str, Any] = {}
        self._kid = ""
        self._key: Any = None
        self.rotate()

    def rotate(self) -> str:
        """Use a fresh signing key and retain existing public keys for verification."""
        key = self._rsa.generate_private_key(public_exponent=65537, key_size=2048)
        kid = secrets.token_urlsafe(12)
        with self._lock:
            self._public[kid] = key.public_key()
            self._kid, self._key = kid, key
        return kid

    def retire(self, kid: str) -> None:
        """Remove a previously published key from the issuer."""
        with self._lock:
            if kid == self._kid:
                raise ValueError("Rotate before retiring the current key")
            self._public.pop(kid, None)

    def jwks(self) -> dict[str, list[dict[str, Any]]]:
        """Publish only the public key material for known signing keys."""
        with self._lock:
            keys = tuple(self._public.items())
        return {
            "keys": [
                {
                    **json.loads(self._jwt.algorithms.RSAAlgorithm.to_jwk(key)),
                    "kid": kid,
                    "alg": "RS256",
                    "use": "sig",
                }
                for kid, key in keys
            ]
        }

    def _issue(
        self,
        subject: str,
        audience: str,
        ttl: int,
        token_type: str,
        claims: dict[str, object],
    ) -> str:
        now = int(self._clock())
        with self._lock:
            key, kid = self._key, self._kid
        return cast(
            str,
            self._jwt.encode(
                {
                    "iss": self.issuer,
                    "sub": subject,
                    "aud": audience,
                    "iat": now,
                    "exp": now + ttl,
                    "jti": secrets.token_urlsafe(18),
                    **claims,
                },
                key,
                algorithm="RS256",
                headers={"kid": kid, "typ": token_type},
            ),
        )

    def issue_access(
        self, subject: str, client_id: str, scopes: tuple[str, ...], ttl: int
    ) -> str:
        """Issue a JWT access token for the configured resource audience."""
        return self._issue(
            subject,
            self.audience,
            ttl,
            "at+jwt",
            {"client_id": client_id, "scope": " ".join(scopes)},
        )

    def issue_identity(
        self, subject: str, client_id: str, ttl: int, nonce: str | None
    ) -> str:
        """Issue an ID token for the OAuth client and its authorization nonce."""
        return self._issue(
            subject, client_id, ttl, "JWT", {} if nonce is None else {"nonce": nonce}
        )

    def _verify(
        self, token: str, audience: str, token_type: str
    ) -> dict[str, Any] | None:
        try:
            header = self._jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("typ") != token_type or not isinstance(kid, str):
                return None
            with self._lock:
                key = self._public.get(kid)
            if key is None:
                return None
            claims = self._jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=audience,
                options={
                    "require": ["exp", "iat", "sub", "jti", "iss", "aud"],
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except (self._jwt.InvalidTokenError, TypeError, ValueError):
            return None
        now = self._clock()
        not_before = claims.get("nbf", claims["iat"])
        if (
            type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or type(not_before) is not int
            or claims["iat"] > now
            or not_before > now
            or claims["exp"] <= now
            or not isinstance(claims["sub"], str)
            or not claims["sub"]
        ):
            return None
        return cast(dict[str, Any], claims)

    def verify_access(self, token: str) -> dict[str, Any] | None:
        """Verify signature, issuer, resource audience, time, and access token type."""
        return self._verify(token, self.audience, "at+jwt")

    def verify_identity(
        self, token: str, client_id: str, *, nonce: str | None = None
    ) -> dict[str, Any] | None:
        """Verify an ID token for the client and its expected nonce."""
        claims = self._verify(token, client_id, "JWT")
        if claims is None or claims.get("nonce") != nonce:
            return None
        return claims

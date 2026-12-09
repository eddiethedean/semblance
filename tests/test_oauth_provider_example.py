"""The fictional provider example composes public OAuth extension points."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

from examples.custom_oauth_provider.app import PATHS, app
from fastapi.testclient import TestClient

_CALLBACK = "http://localhost:8000/callback"
_VERIFIER = "v" * 43
_CHALLENGE = (
    urlsafe_b64encode(sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


def test_custom_provider_discovery_and_error_format_match_openapi() -> None:
    with TestClient(app, base_url="http://localhost:8000") as client:
        metadata = client.get("/.well-known/bookshelf-authorization-server")
        rejected = client.post(
            PATHS.token,
            auth=("bookshelf-service", "wrong-secret"),
            data={"grant_type": "client_credentials"},
        )
        token_operation = client.get("/openapi.json").json()["paths"][PATHS.token][
            "post"
        ]

    assert metadata.status_code == 200
    assert metadata.json()["issuer"] == "http://localhost:8000/identity"
    assert metadata.json()["authorization_endpoint"] == (
        f"http://localhost:8000{PATHS.authorize}"
    )
    assert metadata.json()["token_endpoint"] == f"http://localhost:8000{PATHS.token}"
    assert metadata.json()["provider_documentation"] == (
        "https://books.example.test/oauth"
    )
    assert rejected.status_code == 401
    assert rejected.json() == {
        "code": "invalid_client",
        "message": "Invalid client credentials.",
    }
    assert token_operation["responses"]["401"]["content"]["application/json"][
        "schema"
    ]["required"] == ["code", "message"]


def test_custom_provider_interactive_pkce_refresh_and_revoke_flow() -> None:
    with TestClient(app, base_url="http://localhost:8000") as client:
        authorization = client.get(
            PATHS.authorize,
            params={
                "response_type": "code",
                "client_id": "bookshelf-browser",
                "redirect_uri": _CALLBACK,
                "scope": "books:read offline_access",
                "state": "bookshelf-state",
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
            },
        )
        assert authorization.status_code == 200
        assert "Bookshelf access request" in authorization.text
        assert "books:read" in authorization.text
        transaction = authorization.text.split('name=\'transaction\' value=\'')[
            1
        ].split("'", 1)[0]

        consent = client.post(
            "/identity/consent",
            data={"transaction": transaction, "decision": "allow"},
            follow_redirects=False,
        )
        callback = urlsplit(consent.headers["location"])
        code = parse_qs(callback.query)["code"][0]
        assert parse_qs(callback.query)["state"] == ["bookshelf-state"]

        issued = client.post(
            PATHS.token,
            data={
                "grant_type": "authorization_code",
                "client_id": "bookshelf-browser",
                "code": code,
                "code_verifier": _VERIFIER,
                "redirect_uri": _CALLBACK,
            },
        )
        tokens = issued.json()
        books = client.get(
            "/books", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        refreshed = client.post(
            PATHS.token,
            data={
                "grant_type": "refresh_token",
                "client_id": "bookshelf-browser",
                "refresh_token": tokens["refresh_token"],
            },
        )
        revoked = client.post(
            PATHS.revoke,
            data={
                "client_id": "bookshelf-browser",
                "token": refreshed.json()["access_token"],
            },
        )
        revoked_resource = client.get(
            "/books",
            headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
        )

    assert issued.status_code == 200
    assert tokens["scope"] == "books:read offline_access"
    assert books.status_code == 200
    assert len(books.json()) == 3
    assert refreshed.status_code == 200
    assert refreshed.json()["refresh_token"] != tokens["refresh_token"]
    assert revoked.status_code == 200
    assert revoked_resource.status_code == 401

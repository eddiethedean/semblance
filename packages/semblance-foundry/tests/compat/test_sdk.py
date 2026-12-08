"""Exercise the official SDK against a local Foundry mock over HTTP."""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI

from semblance_foundry import (
    FoundryMock,
    FoundryMockConfig,
    OAuthClientCredentials,
    OAuthPublicClient,
    oauth,
)

foundry_sdk = pytest.importorskip("foundry_sdk")
httpx = pytest.importorskip("httpx")

CLIENT_ID = "test-service"
CLIENT_SECRET = "local-test-secret"
SCOPE = "api:use-ontologies-read"
PUBLIC_ID = "test-browser"
REDIRECT = "http://127.0.0.1:8000/callback"


@pytest.fixture
def hostname(serve_foundry: Callable[[Callable[[str], FastAPI]], str]) -> str:
    def create_app(_origin: str) -> FastAPI:
        return (
            FoundryMock(
                FoundryMockConfig(
                    auth="strict",
                    oauth_clients=(
                        OAuthClientCredentials(CLIENT_ID, CLIENT_SECRET, (SCOPE,)),
                        OAuthPublicClient(PUBLIC_ID, (REDIRECT,), (SCOPE,)),
                    ),
                )
            )
            .load_bundled_fixture()
            .as_fastapi()
        )

    return serve_foundry(create_app)


@pytest.mark.sdk
def test_sdk_lists_ontologies_with_client_credentials(hostname: str) -> None:
    auth = foundry_sdk.ConfidentialClientAuth(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        scopes=[SCOPE],
        should_refresh=False,
    )
    client = foundry_sdk.FoundryClient(
        auth=auth,
        hostname=hostname,
        config=foundry_sdk.Config(scheme="http", timeout=5),
    )
    assert [item.api_name for item in client.ontologies.Ontology.list().data] == [
        "acme"
    ]
    assert auth.get_token().expires_in == 3600
    assert auth.get_token().refresh_token is None


@pytest.mark.sdk
def test_sdk_uses_token_issued_with_basic_auth(hostname: str) -> None:
    response = httpx.post(
        f"http://{hostname}/multipass/api/oauth2/token",
        auth=(CLIENT_ID, CLIENT_SECRET),
        data={"grant_type": "client_credentials", "scope": SCOPE},
        timeout=5,
        trust_env=False,
    )
    response.raise_for_status()
    client = foundry_sdk.FoundryClient(
        auth=foundry_sdk.UserTokenAuth(token=response.json()["access_token"]),
        hostname=hostname,
        config=foundry_sdk.Config(scheme="http", timeout=5),
    )
    assert [item.api_name for item in client.ontologies.Ontology.list().data] == [
        "acme"
    ]


@pytest.mark.sdk
@pytest.mark.parametrize(
    "expire_before_sign_out", [False, True], ids=["valid-token", "expired-token"]
)
def test_sdk_pkce_sign_in_refresh_and_sign_out(
    hostname: str, monkeypatch: pytest.MonkeyPatch, expire_before_sign_out: bool
) -> None:
    elapsed = 0
    start = time.time()
    monkeypatch.setattr(oauth, "monotonic", lambda: float(elapsed))
    # Advance only the OAuth clocks to drive real SDK refresh without sleeping.
    from foundry_sdk._core import oauth_utils

    monkeypatch.setattr(
        oauth_utils, "time", SimpleNamespace(time=lambda: start + elapsed)
    )
    config = foundry_sdk.Config(scheme="http", timeout=5)
    auth = foundry_sdk.PublicClientAuth(
        client_id=PUBLIC_ID,
        redirect_url=REDIRECT,
        hostname=hostname,
        scopes=[SCOPE],
        should_refresh=False,
        config=config,
    )
    with httpx.Client(
        base_url=f"http://{hostname}", timeout=5, trust_env=False
    ) as http:
        authorization = http.get(auth.sign_in(), follow_redirects=False)
        assert authorization.status_code == 302
        callback = urlsplit(authorization.headers["location"])
        assert callback._replace(query="").geturl() == REDIRECT
        params = parse_qs(callback.query)
        auth.set_token(params["code"][0], params["state"][0])
        client = foundry_sdk.FoundryClient(auth=auth, hostname=hostname, config=config)
        original = auth.get_token()
        assert original.refresh_token
        assert [item.api_name for item in client.ontologies.Ontology.list().data] == [
            "acme"
        ]

        elapsed = 3601
        assert (
            http.get(
                "/api/v2/ontologies",
                headers={"Authorization": f"Bearer {original.access_token}"},
            ).status_code
            == 401
        )
        assert [item.api_name for item in client.ontologies.Ontology.list().data] == [
            "acme"
        ]
        rotated = auth.get_token()
        assert rotated.access_token != original.access_token
        assert rotated.refresh_token
        assert rotated.refresh_token != original.refresh_token

        if expire_before_sign_out:
            elapsed += rotated.expires_in + 1
            expired = http.get(
                "/api/v2/ontologies",
                headers={"Authorization": f"Bearer {rotated.access_token}"},
            )
            assert expired.status_code == 401
        auth.sign_out()
        assert (
            http.get(
                "/api/v2/ontologies",
                headers={"Authorization": f"Bearer {rotated.access_token}"},
            ).status_code
            == 401
        )
        rejected = http.post(
            "/multipass/api/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "client_id": PUBLIC_ID,
                "refresh_token": rotated.refresh_token,
            },
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"] == "invalid_grant"

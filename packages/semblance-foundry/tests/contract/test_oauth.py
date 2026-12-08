from base64 import b64encode, urlsafe_b64encode
from collections.abc import Iterator
from hashlib import sha256
from urllib.parse import parse_qs, quote_plus, urlsplit

import pytest
from fastapi.testclient import TestClient

from semblance_foundry import (
    FoundryMockConfig,
    OAuthClientCredentials,
    OAuthPublicClient,
    TokenGrant,
    oauth,
)
from semblance_foundry.testing import foundry_test_client

TOKEN_PATH = "/multipass/api/oauth2/token"
AUTHORIZE_PATH = "/multipass/api/oauth2/authorize"
REVOKE_PATH = "/multipass/api/oauth2/revoke_token"
ONTOLOGIES_PATH = "/api/v2/ontologies"
CLIENT_ID = "local:service"
CLIENT_SECRET = "fake +:sécret"
SCOPE = "api:use-ontologies-read"
WRITE_SCOPE = "api:use-ontologies-write"
GRANT = {"grant_type": "client_credentials"}
FORM = {**GRANT, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
PUBLIC_ID = "local-browser"
OTHER_ID = "other-browser"
REDIRECT = "http://localhost:8000/callback?app=acme"
VERIFIER = "a" * 43
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
AUTHORIZE = {
    "client_id": PUBLIC_ID,
    "redirect_uri": REDIRECT,
    "response_type": "code",
    "state": "demo + state",
    "code_challenge": CHALLENGE,
    "code_challenge_method": "S256",
    "scope": f"{SCOPE} offline_access",
}
EXCHANGE = {
    "client_id": PUBLIC_ID,
    "redirect_uri": REDIRECT,
    "code_verifier": VERIFIER,
    "grant_type": "authorization_code",
}


def _basic(client_id: str, secret: str) -> str:
    encoded = f"{quote_plus(client_id)}:{quote_plus(secret)}".encode("ascii")
    return "Basic " + b64encode(encoded).decode("ascii")


@pytest.fixture
def oauth_config() -> FoundryMockConfig:
    return FoundryMockConfig(
        auth="strict",
        tokens=(TokenGrant("static-token"),),
        oauth_clients=(
            OAuthClientCredentials(CLIENT_ID, CLIENT_SECRET, (SCOPE,), (REDIRECT,)),
            OAuthPublicClient(PUBLIC_ID, (REDIRECT,), (SCOPE, WRITE_SCOPE)),
            OAuthPublicClient(OTHER_ID, (REDIRECT,), (SCOPE,)),
        ),
        oauth_access_token_ttl=10,
    )


@pytest.fixture
def oauth_client(oauth_config: FoundryMockConfig) -> Iterator[TestClient]:
    with foundry_test_client(config=oauth_config) as client:
        yield client


@pytest.mark.parametrize("basic", [False, True], ids=["form", "basic"])
def test_client_credentials_authorize_ontology_reads(
    oauth_client: TestClient, basic: bool
) -> None:
    form = GRANT if basic else FORM
    headers = {"Authorization": _basic(CLIENT_ID, CLIENT_SECRET)} if basic else {}
    response = oauth_client.post(
        TOKEN_PATH, data={**form, "scope": f"{SCOPE} offline_access"}, headers=headers
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Pragma"] == "no-cache"
    body = response.json()
    token = body.pop("access_token")
    assert token
    assert body == {"token_type": "Bearer", "expires_in": 10, "scope": SCOPE}

    ontologies = oauth_client.get(
        ONTOLOGIES_PATH, headers={"Authorization": f"Bearer {token}"}
    )
    assert ontologies.status_code == 200
    assert ontologies.json()["data"][0]["apiName"] == "acme"
    assert oauth_client.get(ONTOLOGIES_PATH).status_code == 401


def test_oauth_tokens_expire_and_are_local_to_one_mock(
    oauth_config: FoundryMockConfig,
    oauth_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    token = oauth_client.post(TOKEN_PATH, data=FORM).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    with foundry_test_client(config=oauth_config) as other:
        assert other.get(ONTOLOGIES_PATH, headers=headers).status_code == 401

    now = 9.0
    assert oauth_client.get(ONTOLOGIES_PATH, headers=headers).status_code == 200
    now = 10.0
    assert oauth_client.get(ONTOLOGIES_PATH, headers=headers).status_code == 401

    replacement = oauth_client.post(TOKEN_PATH, data=FORM).json()["access_token"]
    assert replacement != token
    assert (
        oauth_client.get(
            ONTOLOGIES_PATH, headers={"Authorization": f"Bearer {replacement}"}
        ).status_code
        == 200
    )
    assert (
        oauth_client.get(
            ONTOLOGIES_PATH, headers={"Authorization": "Bearer static-token"}
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    ("form", "authorization", "status", "error"),
    [
        ({}, None, 400, "invalid_request"),
        ({"grant_type": "password"}, None, 400, "unsupported_grant_type"),
        ({**FORM, "scope": "api:write-data"}, None, 400, "invalid_scope"),
        ({**FORM, "client_secret": "wrong"}, None, 400, "invalid_client"),
        ({**FORM, "client_id": "unknown"}, None, 400, "invalid_client"),
        (GRANT, _basic(CLIENT_ID, "wrong"), 401, "invalid_client"),
        (GRANT, "Basic !", 401, "invalid_client"),
        (FORM, _basic(CLIENT_ID, CLIENT_SECRET), 400, "invalid_request"),
    ],
)
def test_oauth_rejects_invalid_requests(
    oauth_client: TestClient,
    form: dict[str, str],
    authorization: str | None,
    status: int,
    error: str,
) -> None:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if authorization is not None:
        headers["Authorization"] = authorization
    response = oauth_client.post(TOKEN_PATH, data=form, headers=headers)
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "error_description"}
    assert body["error"] == error
    assert CLIENT_ID not in body["error_description"]
    assert CLIENT_SECRET not in body["error_description"]
    if status == 401:
        assert response.headers["WWW-Authenticate"].startswith("Basic ")


def test_oauth_rejects_json_and_duplicate_form_fields(oauth_client: TestClient) -> None:
    json_response = oauth_client.post(TOKEN_PATH, json=FORM)
    duplicate = oauth_client.post(
        TOKEN_PATH,
        data={**FORM, "client_id": [CLIENT_ID, CLIENT_ID]},
    )
    for response in (json_response, duplicate):
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_request"


def test_oauth_is_opt_in(client: TestClient) -> None:
    assert client.post(TOKEN_PATH, data=FORM).status_code == 404
    assert client.get(AUTHORIZE_PATH, params=AUTHORIZE).status_code == 404
    assert client.post(REVOKE_PATH, data={"token": "unknown"}).status_code == 404


def _code(client: TestClient, **overrides: str) -> str:
    response = client.get(
        AUTHORIZE_PATH, params={**AUTHORIZE, **overrides}, follow_redirects=False
    )
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.hostname == "localhost"
    assert location.path == "/callback"
    query = parse_qs(location.query)
    assert query["app"] == ["acme"]
    assert query["state"] == [AUTHORIZE["state"]]
    return query["code"][0]


def _refresh(token: str, client_id: str = PUBLIC_ID) -> dict[str, str]:
    return {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": token,
    }


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_pkce_code_is_bound_to_request_and_single_use(oauth_client: TestClient) -> None:
    exchange = {**EXCHANGE, "code": _code(oauth_client)}
    for wrong in (
        {"code_verifier": "b" * 43},
        {"code_verifier": "bad length"},
        {"redirect_uri": "http://localhost:8000/other"},
        {"client_id": OTHER_ID},
    ):
        response = oauth_client.post(TOKEN_PATH, data={**exchange, **wrong})
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"

    response = oauth_client.post(TOKEN_PATH, data=exchange)
    assert response.status_code == 200
    tokens = response.json()
    assert tokens["refresh_token"]
    assert (
        oauth_client.get(
            ONTOLOGIES_PATH, headers=_bearer(tokens["access_token"])
        ).status_code
        == 200
    )
    assert (
        oauth_client.post(TOKEN_PATH, data=exchange).json()["error"] == "invalid_grant"
    )


@pytest.mark.parametrize(
    "override",
    [
        {"redirect_uri": "https://unregistered.example/callback"},
        {"code_challenge_method": "plain"},
        {"code_challenge": ""},
        {"scope": "api:write-data"},
    ],
)
def test_invalid_authorization_request_does_not_redirect(
    oauth_client: TestClient, override: dict[str, str]
) -> None:
    response = oauth_client.get(
        AUTHORIZE_PATH, params={**AUTHORIZE, **override}, follow_redirects=False
    )
    assert response.status_code == 400
    assert "location" not in response.headers
    assert response.headers["content-type"].startswith("text/html")


def test_simulated_consent_denial_returns_state(
    oauth_config: FoundryMockConfig,
) -> None:
    oauth_config.oauth_auto_approve = False
    with foundry_test_client(config=oauth_config) as client:
        response = client.get(AUTHORIZE_PATH, params=AUTHORIZE, follow_redirects=False)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers["location"]).query) == {
        "app": ["acme"],
        "error": ["access_denied"],
        "state": [AUTHORIZE["state"]],
    }


def test_authorization_code_expires_and_offline_access_is_opt_in(
    oauth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    code = _code(oauth_client, scope=SCOPE)
    now = 600.0
    expired = oauth_client.post(TOKEN_PATH, data={**EXCHANGE, "code": code})
    assert expired.status_code == 400
    assert expired.json()["error"] == "invalid_grant"

    code = _code(oauth_client, scope=SCOPE)
    response = oauth_client.post(TOKEN_PATH, data={**EXCHANGE, "code": code})
    assert response.status_code == 200
    assert "refresh_token" not in response.json()


def test_confidential_pkce_requires_client_authentication(
    oauth_client: TestClient,
) -> None:
    code = _code(oauth_client, client_id=CLIENT_ID)
    exchange = {**EXCHANGE, "code": code}
    del exchange["client_id"]
    credentials = {"Authorization": _basic(CLIENT_ID, CLIENT_SECRET)}
    response = oauth_client.post(TOKEN_PATH, data=exchange, headers=credentials)
    assert response.status_code == 200
    refresh = response.json()["refresh_token"]
    assert (
        oauth_client.post(TOKEN_PATH, data=_refresh(refresh, CLIENT_ID)).json()["error"]
        == "invalid_client"
    )
    response = oauth_client.post(
        TOKEN_PATH,
        data={**_refresh(refresh, CLIENT_ID), "client_secret": CLIENT_SECRET},
    )
    assert response.status_code == 200
    assert response.json()["refresh_token"] != refresh


def test_refresh_rotation_grace_and_late_reuse(
    oauth_config: FoundryMockConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth_config.oauth_access_token_ttl = 3600
    now = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    with foundry_test_client(config=oauth_config) as client:
        first = client.post(TOKEN_PATH, data={**EXCHANGE, "code": _code(client)}).json()
        initial = _refresh(first["refresh_token"])
        rotated = client.post(TOKEN_PATH, data=initial).json()
        assert rotated["refresh_token"] != first["refresh_token"]
        assert rotated["access_token"] != first["access_token"]
        now = 59.0
        retried = client.post(TOKEN_PATH, data=initial).json()
        assert retried["refresh_token"] == rotated["refresh_token"]
        assert retried["access_token"] == rotated["access_token"]
        assert retried["expires_in"] == 3541
        now = 60.0
        reuse = client.post(TOKEN_PATH, data=initial)
        assert reuse.status_code == 400
        assert reuse.json()["error"] == "invalid_grant"
        for tokens in (first, rotated):
            assert (
                client.get(
                    ONTOLOGIES_PATH, headers=_bearer(tokens["access_token"])
                ).status_code
                == 401
            )
        assert (
            client.post(TOKEN_PATH, data=_refresh(rotated["refresh_token"])).json()[
                "error"
            ]
            == "invalid_grant"
        )


def test_inactive_refresh_token_expires(
    oauth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    first = oauth_client.post(
        TOKEN_PATH, data={**EXCHANGE, "code": _code(oauth_client)}
    ).json()
    now = 30 * 24 * 60 * 60
    response = oauth_client.post(TOKEN_PATH, data=_refresh(first["refresh_token"]))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_refresh_can_request_narrower_access_without_changing_the_grant(
    oauth_client: TestClient,
) -> None:
    original_scope = f"{SCOPE} {WRITE_SCOPE} offline_access"
    code = _code(oauth_client, scope=original_scope)
    first = oauth_client.post(TOKEN_PATH, data={**EXCHANGE, "code": code}).json()
    assert first["scope"] == original_scope
    refresh = _refresh(first["refresh_token"])

    expanded = oauth_client.post(
        TOKEN_PATH, data={**refresh, "scope": f"{SCOPE} api:use-filesystem-read"}
    )
    assert expanded.status_code == 400
    assert expanded.json()["error"] == "invalid_scope"

    request = {**refresh, "scope": SCOPE}
    narrowed = oauth_client.post(TOKEN_PATH, data=request)
    assert narrowed.status_code == 200
    narrow_tokens = narrowed.json()
    assert narrow_tokens["scope"] == SCOPE
    assert narrow_tokens["refresh_token"] != first["refresh_token"]
    retry = oauth_client.post(TOKEN_PATH, data=request).json()
    assert retry["access_token"] == narrow_tokens["access_token"]
    assert retry["refresh_token"] == narrow_tokens["refresh_token"]

    full = oauth_client.post(TOKEN_PATH, data=_refresh(narrow_tokens["refresh_token"]))
    assert full.status_code == 200
    full_tokens = full.json()
    assert full_tokens["scope"] == original_scope

    # A delayed retry must still honor the narrower scope after another rotation.
    delayed = oauth_client.post(TOKEN_PATH, data=request).json()
    assert delayed["scope"] == SCOPE
    assert delayed["access_token"] != full_tokens["access_token"]
    assert delayed["refresh_token"] == full_tokens["refresh_token"]


@pytest.mark.parametrize("expire_via", ["lookup", "issuance"])
def test_sign_out_with_expired_access_token_revokes_the_grant(
    oauth_client: TestClient, monkeypatch: pytest.MonkeyPatch, expire_via: str
) -> None:
    now = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    code = _code(oauth_client)
    first = oauth_client.post(TOKEN_PATH, data={**EXCHANGE, "code": code}).json()
    now = 5.0
    rotated = oauth_client.post(
        TOKEN_PATH, data=_refresh(first["refresh_token"])
    ).json()
    now = 10.0
    expired = _bearer(first["access_token"])
    if expire_via == "lookup":
        assert oauth_client.get(ONTOLOGIES_PATH, headers=expired).status_code == 401
    else:
        assert oauth_client.post(TOKEN_PATH, data=FORM).status_code == 200
    current = _bearer(rotated["access_token"])
    assert oauth_client.get(ONTOLOGIES_PATH, headers=current).status_code == 200

    response = oauth_client.post(
        REVOKE_PATH, data={"client_id": PUBLIC_ID, "token": first["access_token"]}
    )
    assert response.status_code == 200
    assert oauth_client.get(ONTOLOGIES_PATH, headers=current).status_code == 401
    rejected = oauth_client.post(TOKEN_PATH, data=_refresh(rotated["refresh_token"]))
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("token_type", ["access_token", "refresh_token"])
def test_revocation_is_client_bound_and_idempotent(
    oauth_client: TestClient, token_type: str
) -> None:
    tokens = oauth_client.post(
        TOKEN_PATH, data={**EXCHANGE, "code": _code(oauth_client)}
    ).json()
    access = _bearer(tokens["access_token"])
    token = tokens[token_type]
    other_revoke = oauth_client.post(
        REVOKE_PATH, data={"client_id": OTHER_ID, "token": token}
    )
    assert other_revoke.status_code == 200
    assert oauth_client.get(ONTOLOGIES_PATH, headers=access).status_code == 200
    assert (
        oauth_client.post(
            TOKEN_PATH, data=_refresh(tokens["refresh_token"], OTHER_ID)
        ).json()["error"]
        == "invalid_grant"
    )

    for _ in range(2):
        response = oauth_client.post(
            REVOKE_PATH, data={"client_id": PUBLIC_ID, "token": token}
        )
        assert response.status_code == 200
        assert response.content == b""
    assert oauth_client.get(ONTOLOGIES_PATH, headers=access).status_code == 401
    assert (
        oauth_client.post(TOKEN_PATH, data=_refresh(tokens["refresh_token"])).json()[
            "error"
        ]
        == "invalid_grant"
    )


def test_basic_revocation_of_client_credentials(oauth_client: TestClient) -> None:
    credentials = {"Authorization": _basic(CLIENT_ID, CLIENT_SECRET)}
    token = oauth_client.post(TOKEN_PATH, data=GRANT, headers=credentials).json()[
        "access_token"
    ]
    assert (
        oauth_client.post(
            REVOKE_PATH, data={"token": token}, headers=credentials
        ).status_code
        == 200
    )
    assert oauth_client.get(ONTOLOGIES_PATH, headers=_bearer(token)).status_code == 401

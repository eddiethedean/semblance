"""Exercise the core OAuth router and route authentication over HTTP."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance import test_client as make_test_client
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import OAuthPaths, create_oauth_router

_PATHS = OAuthPaths("/auth/authorize", "/auth/token", "/auth/revoke")
_POLICY = OAuthPolicy(10, 30, 90, 5, refresh_scope="offline_access")
_REDIRECT = "http://localhost:8080/callback"
_SERVICE = ClientRegistration("service", "example-secret", scopes=("records:read",))
_BROWSER = ClientRegistration(
    "browser", redirect_uris=(_REDIRECT,), scopes=("records:read",)
)
_VERIFIER = "v" * 43
_CHALLENGE = (
    urlsafe_b64encode(sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
_AUTHORIZE = {
    "client_id": _BROWSER.client_id,
    "redirect_uri": _REDIRECT,
    "response_type": "code",
    "code_challenge": _CHALLENGE,
    "code_challenge_method": "S256",
    "scope": "records:read offline_access",
    "state": "example-state + punctuation",
}


class Empty(BaseModel):
    pass


class Record(BaseModel):
    label: str = "record"


def _client(engine: OAuthEngine) -> TestClient:
    api = SemblanceAPI()

    @api.get("/public", input=Empty, output=Record)
    def public() -> None:
        pass

    @api.get("/static", input=Empty, output=Record, bearer_tokens=["static"])
    def static() -> None:
        pass

    @api.get("/issued", input=Empty, output=Record, oauth=engine)
    def issued() -> None:
        pass

    @api.post(
        "/either", input=Empty, output=Record, oauth=engine, bearer_tokens=["static"]
    )
    def either() -> None:
        pass

    app = api.as_fastapi()
    app.include_router(create_oauth_router(engine, paths=_PATHS))
    return make_test_client(app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_client_credentials_protect_only_opted_in_routes() -> None:
    now = 0.0
    engine = OAuthEngine((_SERVICE,), _POLICY, clock=lambda: now)
    with _client(engine) as client:
        assert client.get("/public").status_code == 200
        assert client.get("/static", headers=_bearer("static")).status_code == 200
        assert client.get("/issued", headers=_bearer("static")).status_code == 401
        assert (
            client.post("/either", headers=_bearer("static"), json={}).status_code
            == 200
        )
        rejected = client.get("/issued")
        assert rejected.status_code == 401
        assert rejected.headers["WWW-Authenticate"] == "Bearer"

        token = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert token.status_code == 200
        assert token.json()["scope"] == "records:read"
        headers = _bearer(token.json()["access_token"])
        assert client.get("/issued", headers=headers).status_code == 200
        assert client.post("/either", headers=headers, json={}).status_code == 200
        assert client.get("/static", headers=headers).status_code == 401

        with _client(OAuthEngine((_SERVICE,), _POLICY)) as other:
            assert other.get("/issued", headers=headers).status_code == 401
        now = 10.0
        assert client.get("/issued", headers=headers).status_code == 401
        paths = client.get("/openapi.json").json()["paths"]
        assert "401" in paths["/issued"]["get"]["responses"]
        assert "401" not in paths["/public"]["get"]["responses"]
        assert set((_PATHS.authorize, _PATHS.token, _PATHS.revoke)) <= paths.keys()


def test_pkce_refresh_and_revocation_through_core_router() -> None:
    engine = OAuthEngine((_BROWSER,), _POLICY)
    with _client(engine) as client:
        authorization = client.get(
            _PATHS.authorize,
            params=_AUTHORIZE,
            follow_redirects=False,
        )
        assert authorization.status_code == 302
        callback = parse_qs(urlsplit(authorization.headers["location"]).query)
        assert callback["state"] == [_AUTHORIZE["state"]]
        exchanged = client.post(
            _PATHS.token,
            data={
                "grant_type": "authorization_code",
                "client_id": _BROWSER.client_id,
                "code": callback["code"][0],
                "code_verifier": _VERIFIER,
                "redirect_uri": _REDIRECT,
            },
        )
        assert exchanged.status_code == 200
        before = exchanged.json()
        assert (
            client.get("/issued", headers=_bearer(before["access_token"])).status_code
            == 200
        )

        refresh = {"grant_type": "refresh_token", "client_id": _BROWSER.client_id}
        rotated = client.post(
            _PATHS.token,
            data={
                **refresh,
                "refresh_token": before["refresh_token"],
                "scope": "records:read",
            },
        )
        assert rotated.status_code == 200
        after = rotated.json()
        assert after["scope"] == "records:read"
        assert after["refresh_token"] != before["refresh_token"]
        revoked = client.post(
            _PATHS.revoke,
            data={"client_id": _BROWSER.client_id, "token": after["access_token"]},
        )
        assert revoked.status_code == 200
        for tokens in (before, after):
            assert (
                client.get(
                    "/issued", headers=_bearer(tokens["access_token"])
                ).status_code
                == 401
            )
        assert (
            client.post(
                _PATHS.token, data={**refresh, "refresh_token": after["refresh_token"]}
            ).json()["error"]
            == "invalid_grant"
        )


def test_oauth_routes_are_opt_in() -> None:
    app = SemblanceAPI().as_fastapi()
    with make_test_client(app) as client:
        assert client.post("/oauth/token").status_code == 404


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"scope": "records:write"}, "invalid_scope"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
    ],
)
def test_authorization_error_redirects_to_verified_callback(
    overrides: dict[str, str], error: str
) -> None:
    with _client(OAuthEngine((_BROWSER,), _POLICY)) as client:
        response = client.get(
            _PATHS.authorize, params={**_AUTHORIZE, **overrides}, follow_redirects=False
        )
    assert response.status_code == 302
    assert response.headers["Cache-Control"] == "no-store"
    callback = urlsplit(response.headers["Location"])
    assert callback._replace(query="").geturl() == _REDIRECT
    query = parse_qs(callback.query)
    assert query["state"] == [_AUTHORIZE["state"]]
    assert query["error"] == [error]
    assert query["error_description"]
    assert "code" not in query


@pytest.mark.parametrize(
    "overrides",
    [{"redirect_uri": "http://localhost:8080/wrong"}, {"client_id": "unknown"}],
)
def test_authorization_error_does_not_redirect_for_unknown_client_or_callback(
    overrides: dict[str, str],
) -> None:
    with _client(OAuthEngine((_BROWSER,), _POLICY)) as client:
        response = client.get(
            _PATHS.authorize, params={**_AUTHORIZE, **overrides}, follow_redirects=False
        )
    assert response.status_code == 400
    assert "location" not in response.headers
    assert response.json()["error"] in {"invalid_request", "unauthorized_client"}


def test_authorization_requires_callback_when_client_has_multiple() -> None:
    second_redirect = "http://localhost:8081/callback"
    browser = ClientRegistration(
        _BROWSER.client_id,
        redirect_uris=(_REDIRECT, second_redirect),
        scopes=("records:read",),
    )
    without_callback = {
        key: value for key, value in _AUTHORIZE.items() if key != "redirect_uri"
    }
    with _client(OAuthEngine((browser,), _POLICY)) as client:
        omitted = client.get(
            _PATHS.authorize, params=without_callback, follow_redirects=False
        )
        explicit = client.get(
            _PATHS.authorize,
            params={**_AUTHORIZE, "redirect_uri": second_redirect},
            follow_redirects=False,
        )

    assert omitted.status_code == 400
    assert omitted.json()["error"] == "invalid_request"
    assert "location" not in omitted.headers
    assert explicit.status_code == 302
    assert urlsplit(explicit.headers["Location"]).netloc == "localhost:8081"


@pytest.mark.parametrize("key", ["client_id", "redirect_uri", "state", "scope"])
def test_duplicate_parameters_redirect_only_when_callback_context_is_unambiguous(
    key: str,
) -> None:
    params = [*_AUTHORIZE.items(), (key, _AUTHORIZE[key])]
    with _client(OAuthEngine((_BROWSER,), _POLICY)) as client:
        response = client.get(_PATHS.authorize, params=params, follow_redirects=False)
    if key == "scope":
        assert response.status_code == 302
        query = parse_qs(urlsplit(response.headers["Location"]).query)
        assert query["error"] == ["invalid_request"]
        assert query["state"] == [_AUTHORIZE["state"]]
    else:
        assert response.status_code == 400
        assert "location" not in response.headers
        assert response.json()["error"] == "invalid_request"


def test_oauth_openapi_describes_requests_and_responses() -> None:
    with _client(OAuthEngine((_SERVICE, _BROWSER), _POLICY)) as client:
        document = client.get("/openapi.json").json()
    paths = document["paths"]
    authorize = paths[_PATHS.authorize]["get"]
    parameters = {p["name"]: p for p in authorize["parameters"]}
    assert parameters.keys() == _AUTHORIZE.keys()
    assert all(p["in"] == "query" for p in parameters.values())
    assert {name for name, p in parameters.items() if p["required"]} == {
        "response_type",
        "client_id",
        "code_challenge",
        "code_challenge_method",
    }
    assert parameters["code_challenge_method"]["schema"]["enum"] == ["S256"]
    assert set(authorize["responses"]) == {"302", "400"}
    assert "Location" in authorize["responses"]["302"]["headers"]

    token = paths[_PATHS.token]["post"]
    revoke = paths[_PATHS.revoke]["post"]
    forms = []
    for operation in (token, revoke):
        assert operation["requestBody"]["required"] is True
        content = operation["requestBody"]["content"]
        assert set(content) == {"application/x-www-form-urlencoded"}
        forms.append(content["application/x-www-form-urlencoded"]["schema"])
        assert set(operation["responses"]) == {"200", "400", "401"}
        assert "WWW-Authenticate" in operation["responses"]["401"]["headers"]

    token_form, revoke_form = forms
    assert token_form["required"] == ["grant_type"]
    assert {
        branch["properties"]["grant_type"]["const"]: set(branch["required"])
        for branch in token_form["oneOf"]
    } == {
        "client_credentials": {"grant_type"},
        "authorization_code": {"grant_type", "code", "code_verifier"},
        "refresh_token": {"grant_type", "refresh_token"},
    }
    assert revoke_form["required"] == ["token"]
    token_ref = token["responses"]["200"]["content"]["application/json"]["schema"][
        "$ref"
    ]
    token_schema = document["components"]["schemas"][token_ref.rsplit("/", 1)[-1]]
    assert set(token_schema["required"]) == {"access_token", "token_type", "expires_in"}
    assert "refresh_token" in token_schema["properties"]
    assert "content" not in revoke["responses"]["200"]


def test_issuer_grant_configuration_filters_routes_and_openapi() -> None:
    policy = OAuthPolicy(
        10,
        30,
        90,
        5,
        refresh_scope="offline_access",
        grant_types=("client_credentials",),
    )
    engine = OAuthEngine((_SERVICE, _BROWSER), policy)

    with _client(engine) as client:
        paths = client.get("/openapi.json").json()["paths"]
        token_operation = paths[_PATHS.token]["post"]
        token_schema = token_operation["requestBody"]["content"][
            "application/x-www-form-urlencoded"
        ]["schema"]
        assert _PATHS.authorize not in paths
        assert [
            branch["properties"]["grant_type"]["const"]
            for branch in token_schema["oneOf"]
        ] == ["client_credentials"]
        assert client.get(_PATHS.authorize).status_code == 404

        disabled = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "authorization_code", "code": "unused"},
        )
        assert disabled.status_code == 400
        assert disabled.json()["error"] == "unsupported_grant_type"
        enabled = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert enabled.status_code == 200


def test_client_authentication_configuration_restricts_basic_and_form() -> None:
    service = ClientRegistration(
        _SERVICE.client_id,
        "example-secret",
        scopes=("records:read",),
        client_authentication_methods=("client_secret_basic",),
    )
    policy = OAuthPolicy(
        10,
        30,
        90,
        5,
        client_authentication_methods=("client_secret_basic",),
    )

    with _client(OAuthEngine((service,), policy)) as client:
        paths = client.get("/openapi.json").json()["paths"]
        token_schema = paths[_PATHS.token]["post"]["requestBody"]["content"][
            "application/x-www-form-urlencoded"
        ]["schema"]
        revoke_schema = paths[_PATHS.revoke]["post"]["requestBody"]["content"][
            "application/x-www-form-urlencoded"
        ]["schema"]
        assert "client_id" not in token_schema["properties"]
        assert "client_secret" not in token_schema["properties"]
        assert "client_id" not in revoke_schema["properties"]
        assert "client_secret" not in revoke_schema["properties"]

        basic = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert basic.status_code == 200

        form = client.post(
            _PATHS.token,
            data={
                "grant_type": "client_credentials",
                "client_id": _SERVICE.client_id,
                "client_secret": "example-secret",
            },
        )
        assert form.status_code == 400
        assert form.json()["error"] == "invalid_client"


def test_issuer_can_allow_form_authentication_without_basic() -> None:
    policy = OAuthPolicy(
        10,
        30,
        90,
        5,
        client_authentication_methods=("client_secret_post",),
    )

    with _client(OAuthEngine((_SERVICE,), policy)) as client:
        form = client.post(
            _PATHS.token,
            data={
                "grant_type": "client_credentials",
                "client_id": _SERVICE.client_id,
                "client_secret": "example-secret",
            },
        )
        basic = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )

    assert form.status_code == 200
    assert basic.status_code == 401
    assert basic.json()["error"] == "invalid_client"
    assert basic.headers["www-authenticate"] == 'Basic realm="semblance"'


def test_public_client_can_opt_into_the_none_authentication_method() -> None:
    browser = ClientRegistration(
        _BROWSER.client_id,
        redirect_uris=(_REDIRECT,),
        scopes=("records:read",),
        client_authentication_methods=("none",),
    )
    engine = OAuthEngine((browser,), _POLICY)

    with _client(engine) as client:
        authorization = client.get(
            _PATHS.authorize, params=_AUTHORIZE, follow_redirects=False
        )
        callback = parse_qs(urlsplit(authorization.headers["location"]).query)
        exchanged = client.post(
            _PATHS.token,
            data={
                "grant_type": "authorization_code",
                "client_id": browser.client_id,
                "code": callback["code"][0],
                "code_verifier": _VERIFIER,
                "redirect_uri": _REDIRECT,
            },
        )

    assert exchanged.status_code == 200
    assert "access_token" in exchanged.json()

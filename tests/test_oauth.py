"""Exercise the core OAuth router and route authentication over HTTP."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance import test_client as make_test_client
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import (
    OAuthConsentRequest,
    OAuthDiscoveryConfig,
    OAuthPaths,
    OAuthResponseFormatter,
    create_client_credentials_router,
    create_oauth_router,
)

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


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_interactive_consent_uses_shared_browser_bound_transaction(
    decision: str,
) -> None:
    same_origin_redirect = "http://testserver/callback"
    browser = ClientRegistration(
        "browser",
        redirect_uris=(same_origin_redirect,),
        scopes=("records:read",),
    )
    engine = OAuthEngine((browser,), _POLICY)
    prompts: list[OAuthConsentRequest] = []

    def render_consent(prompt: OAuthConsentRequest) -> HTMLResponse:
        prompts.append(prompt)
        return HTMLResponse("<form method='post'></form>")

    app = FastAPI()
    app.include_router(
        create_oauth_router(
            engine,
            paths=_PATHS,
            consent_page=render_consent,
            consent_path="/auth/consent",
        ),
        prefix="/tenant",
    )

    with TestClient(app, root_path="/gateway") as client:
        page = client.get(
            "/gateway/tenant/auth/authorize",
            params={**_AUTHORIZE, "redirect_uri": same_origin_redirect},
            follow_redirects=False,
        )
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert "Path=/gateway/tenant/auth/consent" in page.headers["set-cookie"]
        assert len(prompts) == 1
        prompt = prompts[0]
        transaction_id = prompt.transaction_id
        assert prompt.action_url == "/gateway/tenant/auth/consent"
        assert prompt.client_id == browser.client_id
        assert prompt.scopes == ("records:read", "offline_access")

        paths = app.openapi()["paths"]
        authorize_schema = paths["/tenant/auth/authorize"]["get"]
        assert {"200", "302", "400"} <= authorize_schema["responses"].keys()
        consent_schema = paths["/tenant/auth/consent"]["post"]
        form_schema = consent_schema["requestBody"]["content"][
            "application/x-www-form-urlencoded"
        ]["schema"]
        assert form_schema["required"] == ["transaction", "decision"]
        assert form_schema["properties"]["decision"]["enum"] == ["allow", "deny"]

        transaction = client.post(
            "/gateway/tenant/auth/consent",
            data={"transaction": transaction_id, "decision": decision},
            follow_redirects=False,
        )
        assert transaction.status_code == 302
        callback = parse_qs(urlsplit(transaction.headers["location"]).query)
        assert callback["state"] == [_AUTHORIZE["state"]]
        if decision == "allow":
            assert callback.get("code")
            assert "error" not in callback
        else:
            assert callback["error"] == ["access_denied"]
            assert "code" not in callback

        replay = client.post(
            "/gateway/tenant/auth/consent",
            data={"transaction": transaction_id, "decision": "allow"},
        )

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_request"


@pytest.mark.parametrize(
    "consent_path",
    ["/auth/authorize", "/auth/token", "/auth/consent?unexpected=query"],
)
def test_interactive_consent_path_must_be_distinct_literal(
    consent_path: str,
) -> None:
    with pytest.raises(ValueError, match="OAuth consent path"):
        create_oauth_router(
            OAuthEngine((_BROWSER,), _POLICY),
            paths=_PATHS,
            consent_path=consent_path,
            consent_page=lambda _prompt: HTMLResponse("<form></form>"),
        )


def test_interactive_consent_encodes_browser_path_for_form_and_cookie() -> None:
    callback = "http://testserver/callback"
    browser = ClientRegistration("browser", redirect_uris=(callback,))
    prompt: list[OAuthConsentRequest] = []

    def render_consent(value: OAuthConsentRequest) -> HTMLResponse:
        prompt.append(value)
        return HTMLResponse("consent")

    app = FastAPI()
    app.include_router(
        create_oauth_router(
            OAuthEngine((browser,), _POLICY),
            paths=_PATHS,
            consent_path="/auth/consenté",
            consent_page=render_consent,
        )
    )
    with TestClient(app) as client:
        page = client.get(
            _PATHS.authorize,
            params={**_AUTHORIZE, "redirect_uri": callback},
        )
        assert prompt[0].action_url == "/auth/consent%C3%A9"
        assert "Path=/auth/consent%C3%A9" in page.headers["set-cookie"]
        result = client.post(
            "/auth/consent%C3%A9",
            data={"transaction": prompt[0].transaction_id, "decision": "allow"},
            follow_redirects=False,
        )

    assert result.status_code == 302
    assert parse_qs(urlsplit(result.headers["location"]).query).get("code")


@pytest.mark.parametrize(
    "redirect_uri",
    ["http://localhost:invalid/callback", "http://localhost:65536/callback"],
)
def test_oauth_client_rejects_invalid_redirect_uri_ports(redirect_uri: str) -> None:
    with pytest.raises(ValueError, match="invalid port"):
        ClientRegistration("browser", redirect_uris=(redirect_uri,))


def test_oauth_routes_are_opt_in() -> None:
    app = SemblanceAPI().as_fastapi()
    with make_test_client(app) as client:
        assert client.post("/oauth/token").status_code == 404
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404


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


def test_discovery_is_opt_in_and_uses_root_path_for_public_endpoints() -> None:
    policy = OAuthPolicy(
        10,
        30,
        90,
        5,
        grant_types=("client_credentials",),
        client_authentication_methods=("client_secret_basic",),
    )
    engine = OAuthEngine((_SERVICE,), policy)
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            engine,
            paths=_PATHS,
            include_revoke=False,
            discovery=OAuthDiscoveryConfig(
                paths=("/.well-known/local-oauth",), issuer_path="/issuer"
            ),
        )
    )

    with TestClient(app, root_path="/gateway") as client:
        metadata = client.get("/gateway/.well-known/local-oauth")
        assert metadata.status_code == 200
        assert metadata.json() == {
            "issuer": "http://testserver/gateway/issuer",
            "token_endpoint": "http://testserver/gateway/auth/token",
            "grant_types_supported": ["client_credentials"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            "scopes_supported": ["records:read"],
        }


def test_discovery_supports_explicit_issuer_and_provider_fields() -> None:
    engine = OAuthEngine((_SERVICE,), _POLICY)
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            engine,
            paths=_PATHS,
            discovery=OAuthDiscoveryConfig(
                paths=("/.well-known/provider",),
                issuer_url="https://auth.example.test/tenant",
                additional_metadata={"provider_feature": ["custom-grants"]},
            ),
        )
    )
    with TestClient(app, root_path="/proxy") as client:
        metadata = client.get("/proxy/.well-known/provider").json()

    assert metadata["issuer"] == "https://auth.example.test/tenant"
    assert metadata["authorization_endpoint"] == (
        "http://testserver/proxy/auth/authorize"
    )
    assert metadata["token_endpoint"] == "http://testserver/proxy/auth/token"
    assert metadata["revocation_endpoint"] == "http://testserver/proxy/auth/revoke"
    assert metadata["revocation_endpoint_auth_methods_supported"] == [
        "none",
        "client_secret_basic",
        "client_secret_post",
    ]
    assert metadata["provider_feature"] == ["custom-grants"]


@pytest.mark.parametrize(
    ("base_path", "public_root"),
    [
        ("", "/gateway/mock"),
        ("/public", "/public/gateway/mock"),
        ("/public/gateway", "/public/gateway/mock"),
        ("/public/gateway/mock", "/public/gateway/mock"),
    ],
)
def test_discovery_urls_include_router_prefix_root_path_and_public_base(
    base_path: str, public_root: str
) -> None:
    app = FastAPI()
    mock = FastAPI()
    router = create_oauth_router(
        OAuthEngine((_SERVICE, _BROWSER), _POLICY),
        paths=_PATHS,
        discovery=OAuthDiscoveryConfig(
            paths=("/.well-known/provider",),
            issuer_path="/issuer",
            endpoint_base_url=f"https://public.example.test{base_path}",
        ),
    )
    mock.include_router(router, prefix="/tenant")
    app.mount("/mock", mock)

    with TestClient(app, root_path="/gateway") as client:
        response = client.get("/gateway/mock/tenant/.well-known/provider")
    assert response.status_code == 200
    metadata = response.json()

    public_base = f"https://public.example.test{public_root}/tenant"
    assert metadata["issuer"] == f"{public_base}/issuer"
    assert metadata["token_endpoint"] == f"{public_base}/auth/token"
    assert metadata["authorization_endpoint"] == f"{public_base}/auth/authorize"
    assert metadata["revocation_endpoint"] == f"{public_base}/auth/revoke"


def test_discovery_public_base_can_include_an_intermediate_mount() -> None:
    app = FastAPI()
    region = FastAPI()
    workspace = FastAPI()
    workspace.include_router(
        create_client_credentials_router(
            OAuthEngine((_SERVICE,), _POLICY),
            discovery=OAuthDiscoveryConfig(
                paths=("/metadata",),
                endpoint_base_url="http://testserver/gateway/region",
            ),
        )
    )
    app.mount("/region", region)
    region.mount("/workspace", workspace)

    with TestClient(app, root_path="/gateway") as client:
        response = client.get("/gateway/region/workspace/metadata")
        assert response.status_code == 200
        endpoint = response.json()["token_endpoint"]
        assert endpoint == "http://testserver/gateway/region/workspace/oauth/token"
        issued = client.post(
            endpoint,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert issued.status_code == 200


@pytest.mark.parametrize(
    "router_factory", [create_oauth_router, create_client_credentials_router]
)
def test_discovery_alias_with_a_shared_suffix_advertises_the_same_endpoints(
    router_factory,
) -> None:
    app = FastAPI()
    app.include_router(
        router_factory(
            OAuthEngine((_SERVICE,), _POLICY),
            discovery=OAuthDiscoveryConfig(paths=("/metadata", "/alias/metadata")),
        ),
        prefix="/tenant",
    )

    with TestClient(app) as client:
        primary = client.get("/tenant/metadata")
        alias = client.get("/tenant/alias/metadata")
        assert primary.status_code == alias.status_code == 200
        assert alias.json() == primary.json()
        endpoint = alias.json()["token_endpoint"]
        assert endpoint == "http://testserver/tenant/oauth/token"
        issued = client.post(
            endpoint,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert issued.status_code == 200


def test_discovery_advertises_provider_owned_authorization_endpoint() -> None:
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            OAuthEngine((_BROWSER,), _POLICY),
            paths=_PATHS,
            include_authorize=False,
            discovery=OAuthDiscoveryConfig(
                paths=("/.well-known/provider",),
                authorization_endpoint_url="https://login.example.test/start",
            ),
        )
    )

    with TestClient(app) as client:
        metadata = client.get("/.well-known/provider").json()

    assert metadata["authorization_endpoint"] == "https://login.example.test/start"
    assert "authorization_code" in metadata["grant_types_supported"]
    assert metadata["response_types_supported"] == ["code"]
    assert metadata["code_challenge_methods_supported"] == ["S256"]


def test_discovery_snapshots_provider_metadata_at_configuration_time() -> None:
    provider_metadata = {"feature": {"enabled": True}}
    discovery = OAuthDiscoveryConfig(
        paths=("/.well-known/provider",), additional_metadata=provider_metadata
    )
    provider_metadata["feature"] = {"enabled": False}

    app = FastAPI()
    app.include_router(
        create_oauth_router(OAuthEngine((_SERVICE,), _POLICY), discovery=discovery)
    )
    with TestClient(app) as client:
        metadata = client.get("/.well-known/provider").json()

    assert metadata["feature"] == {"enabled": True}


@pytest.mark.parametrize("field", ["token_endpoint", "device_authorization_endpoint"])
def test_discovery_rejects_reserved_fields(field: str) -> None:
    with pytest.raises(ValueError, match=f"cannot replace generated fields: {field}"):
        OAuthDiscoveryConfig(
            paths=("/.well-known/oauth",),
            additional_metadata={field: "https://wrong.example"},
        )


def test_discovery_rejects_invalid_endpoint_configuration() -> None:
    with pytest.raises(ValueError, match="distinct literal paths"):
        OAuthDiscoveryConfig(paths=([],))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"absolute HTTP\(S\) URL"):
        OAuthDiscoveryConfig(
            paths=("/.well-known/oauth",),
            issuer_url=123,  # type: ignore[arg-type]
        )

    engine = OAuthEngine((_SERVICE,), _POLICY)
    with pytest.raises(ValueError, match="must not overlap"):
        create_oauth_router(
            engine,
            paths=_PATHS,
            discovery=OAuthDiscoveryConfig(paths=(_PATHS.token,)),
        )


def test_client_credentials_router_discovery_reports_only_its_endpoint() -> None:
    engine = OAuthEngine(
        (_SERVICE, _BROWSER),
        OAuthPolicy(
            10,
            30,
            90,
            5,
            refresh_scope="offline_access",
        ),
    )
    app = FastAPI()
    app.include_router(
        create_client_credentials_router(
            engine,
            path=_PATHS.token,
            discovery=OAuthDiscoveryConfig(
                paths=("/.well-known/cc-only",), issuer_path="/issuer"
            ),
        )
    )
    with TestClient(app) as client:
        metadata = client.get("/.well-known/cc-only").json()

    assert metadata["grant_types_supported"] == ["client_credentials"]
    assert "authorization_endpoint" not in metadata
    assert "revocation_endpoint" not in metadata
    assert metadata["token_endpoint"] == f"http://testserver{_PATHS.token}"


def test_client_credentials_discovery_accepts_custom_token_path() -> None:
    app = FastAPI()
    app.include_router(
        create_client_credentials_router(
            OAuthEngine((_SERVICE,), _POLICY),
            path="/oauth/revoke",
            discovery=OAuthDiscoveryConfig(paths=("/.well-known/cc-only",)),
        )
    )

    with TestClient(app) as client:
        metadata = client.get("/.well-known/cc-only").json()

    assert metadata["token_endpoint"] == "http://testserver/oauth/revoke"


def test_client_credentials_response_keeps_an_explicit_empty_scope() -> None:
    app = FastAPI()
    app.include_router(create_oauth_router(OAuthEngine((_SERVICE,), _POLICY)))

    with TestClient(app) as client:
        issued = client.post(
            "/oauth/token",
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials", "scope": "offline_access"},
        )

    assert issued.status_code == 200
    assert issued.json()["scope"] == ""


def test_custom_oauth_response_formatters_control_bodies_and_openapi_only() -> None:
    token_schema = {
        "type": "object",
        "properties": {
            "bearer": {"type": "string"},
            "lifetime": {"type": "integer"},
        },
        "required": ["bearer", "lifetime"],
    }
    error_schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "detail": {"type": "string"},
        },
        "required": ["code", "detail"],
    }
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            OAuthEngine((_SERVICE,), _POLICY),
            paths=_PATHS,
            token_response_formatter=OAuthResponseFormatter(
                lambda tokens: {
                    "bearer": tokens.access_token,
                    "lifetime": tokens.expires_in,
                },
                token_schema,
            ),
            error_response_formatter=OAuthResponseFormatter(
                lambda error: {"code": error.error, "detail": error.description},
                error_schema,
            ),
        )
    )

    with TestClient(app) as client:
        issued = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "example-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert issued.status_code == 200
        assert set(issued.json()) == {"bearer", "lifetime"}
        assert issued.headers["Cache-Control"] == "no-store"

        rejected = client.post(
            _PATHS.token,
            auth=(_SERVICE.client_id, "wrong-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert rejected.status_code == 401
        assert rejected.json() == {
            "code": "invalid_client",
            "detail": "Invalid client credentials.",
        }
        assert rejected.headers["Cache-Control"] == "no-store"
        assert rejected.headers["WWW-Authenticate"] == 'Basic realm="semblance"'

        operation = client.get("/openapi.json").json()["paths"][_PATHS.token]["post"]
        assert (
            operation["responses"]["200"]["content"]["application/json"]["schema"]
            == token_schema
        )
        assert (
            operation["responses"]["401"]["content"]["application/json"]["schema"]
            == error_schema
        )
        assert "WWW-Authenticate" in operation["responses"]["401"]["headers"]

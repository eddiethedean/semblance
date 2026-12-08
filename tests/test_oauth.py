"""Exercise the core OAuth router and route authentication over HTTP."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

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
    verifier = "v" * 43
    challenge = (
        urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    with _client(engine) as client:
        authorization = client.get(
            _PATHS.authorize,
            params={
                "client_id": _BROWSER.client_id,
                "redirect_uri": _REDIRECT,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "records:read offline_access",
                "state": "example-state",
            },
            follow_redirects=False,
        )
        assert authorization.status_code == 302
        callback = parse_qs(urlsplit(authorization.headers["location"]).query)
        assert callback["state"] == ["example-state"]
        exchanged = client.post(
            _PATHS.token,
            data={
                "grant_type": "authorization_code",
                "client_id": _BROWSER.client_id,
                "code": callback["code"][0],
                "code_verifier": verifier,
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

"""Fixture login and resource rules on native Foundry routes."""

import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from semblance.oauth_http import OAuthLoginConfig, OAuthTestUser
from semblance.oidc import OIDCProvider
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    ResponseProjection,
    SecurityPolicy,
    SecurityProfile,
)
from semblance_foundry import (
    FoundryMock,
    FoundryMockConfig,
    FoundryProject,
    OAuthPublicClient,
)

_QUERY = "/api/v2/ontologies/acme/queries/employeesByOffice/execute"
_OBJECTS = "/api/v2/ontologies/acme/objects/Employee"
_OAUTH = "/multipass/api/oauth2"


class PublicEmployee(BaseModel):
    employee_id: str = Field(alias="employeeId")


def test_filters_objects_before_pagination_and_denies_query_before_callback() -> None:
    fixture_scheme = CredentialScheme(
        "api_key",
        name="X-Fixture-Key",
        credentials=(
            FixtureCredential("a", "alice", "fixture-alice"),
            FixtureCredential("b", "bob", "fixture-bob"),
            FixtureCredential("c", "outside", "fixture-outside"),
        ),
    )
    mock = FoundryMock(
        FoundryMockConfig(
            security_projects=(
                FoundryProject("demo-project", {"acme"}, {"reader"}, {"query"}),
            ),
            security=SecurityProfile(
                principals={
                    "alice": Principal("alice", tenant="hq", roles={"reader", "query"}),
                    "bob": Principal("bob", tenant="lab", roles={"reader"}),
                    "outside": Principal("outside", tenant="lab"),
                },
                schemes={"fixture": fixture_scheme},
                default=SecurityPolicy(requirements=(("fixture",),)),
                operations={
                    "GET /api/v2/ontologies/{ontology}/objects/{objectType}": SecurityPolicy(
                        requirements=(("fixture",),),
                        tenant_field="officeId",
                        response_projections=(ResponseProjection(PublicEmployee),),
                    ),
                },
            ),
        )
    ).load_bundled_fixture()
    invocations = []

    def execute(parameters, state):
        invocations.append(parameters)
        return {
            "value": [
                employee.properties
                for employee in state.list_objects("acme", "Employee")
            ]
        }

    mock.register_query("employeesByOffice", execute)
    with TestClient(mock.as_fastapi()) as client:
        lab = {"X-Fixture-Key": "fixture-bob"}
        hq = {"X-Fixture-Key": "fixture-alice"}
        first = client.get(_OBJECTS, headers=lab, params={"pageSize": 1})
        assert first.status_code == 200
        assert first.json()["data"][0]["employeeId"] == "3"
        assert "officeId" not in first.json()["data"][0]
        cursor = first.json()["nextPageToken"]
        assert (
            client.get(_OBJECTS, headers=hq, params={"pageToken": cursor}).status_code
            == 400
        )
        outside = {"X-Fixture-Key": "fixture-outside"}
        assert client.get("/api/v2/ontologies/acme", headers=outside).status_code == 404
        assert client.get("/api/v2/ontologies", headers=outside).json()["data"] == []
        denied = client.post(_QUERY, headers=lab, json={"parameters": {}})
        assert denied.status_code == 403
        assert denied.json()["errorCode"] == "PERMISSION_DENIED"
        assert "X-Request-ID" in denied.headers
        assert invocations == []
        assert client.post(_QUERY, headers=hq, json={"parameters": {}}).json() == {
            "value": [{"employeeId": "1"}, {"employeeId": "2"}]
        }
        assert invocations == [{}]


@pytest.mark.parametrize("signed", [False, True], ids=["opaque", "oidc"])
def test_multipass_fixture_login_binds_user_to_protected_operation(
    signed: bool,
) -> None:
    if signed:
        pytest.importorskip("jwt")
        pytest.importorskip("cryptography")
    issuer = (
        OIDCProvider("http://testserver/_semblance/oidc", "fixture-foundry")
        if signed
        else None
    )
    callback = "http://testserver/callback"
    mock = FoundryMock(
        FoundryMockConfig(
            security=SecurityProfile(
                principals={"alice": Principal("alice", roles={"query"})},
                schemes={"multipass": CredentialScheme("oauth")},
                default=SecurityPolicy(requirements=(("multipass",),), roles={"query"}),
            ),
            oauth_clients=(OAuthPublicClient("browser", (callback,), ("api:read",)),),
            oauth_login=OAuthLoginConfig((OAuthTestUser("alice", "fixture-secret"),)),
            oauth_oidc=issuer,
        )
    ).load_bundled_fixture()
    verifier = "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    with TestClient(mock.as_fastapi(), follow_redirects=False) as client:
        prompt = client.get(
            f"{_OAUTH}/authorize",
            params={
                "client_id": "browser",
                "redirect_uri": callback,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "api:read openid" if signed else "api:read",
                "state": "fixture-state",
            },
        )
        assert prompt.status_code == 200
        match = re.search(r'name="transaction" value="([^"]+)"', prompt.text)
        assert match is not None
        consent = client.post(
            f"{_OAUTH}/consent",
            data={
                "transaction": match[1],
                "decision": "allow",
                "subject": "alice",
                "password": "fixture-secret",
            },
        )
        assert consent.status_code == 302
        code = parse_qs(urlsplit(consent.headers["location"]).query)
        token = client.post(
            f"{_OAUTH}/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "browser",
                "redirect_uri": callback,
                "code": code["code"][0],
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200
        if signed:
            assert token.json()["id_token"]
            assert client.get("/_semblance/oidc/jwks").json()["keys"]
        headers = {"Authorization": "Bearer " + token.json()["access_token"]}
        assert (
            client.post(_QUERY, headers=headers, json={"parameters": {}}).status_code
            == 200
        )

"""OIDC extra on a Databricks workspace simulator."""

import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from semblance.oauth_http import OAuthLoginConfig, OAuthTestUser
from semblance.oidc import OIDCProvider
from semblance.security import (
    CredentialScheme,
    Principal,
    SecurityPolicy,
    SecurityProfile,
)
from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
    OAuthClientCredentials,
)


def test_workspace_oidc_exposes_keys_and_issues_a_user_bound_access_token() -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    provider = OIDCProvider("http://testserver/oidc", "fixture-workspace")
    callback = "http://testserver/callback"
    profile = SecurityProfile(
        principals={"alice": Principal("alice", tenant="workspace")},
        schemes={"oauth": CredentialScheme("oauth")},
        default=SecurityPolicy(requirements=(("oauth",),)),
    )
    app = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            oauth_clients=(
                OAuthClientCredentials("browser", redirect_uris=(callback,)),
            ),
            oauth_login=OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker"),
            oauth_oidc=provider,
            oauth_simulator_revocation=True,
        )
    ).as_fastapi()
    verifier = "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    with TestClient(app, follow_redirects=False) as client:
        metadata = client.get("/oidc/.well-known/openid-configuration").json()
        assert metadata["issuer"] == provider.issuer
        assert client.get(metadata["jwks_uri"]).json()["keys"]
        prompt = client.get(
            "/oidc/v1/authorize",
            params={
                "client_id": "browser",
                "redirect_uri": callback,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "openid all-apis",
                "state": "test",
                "nonce": "random-fixture",
            },
        )
        transaction = re.search(r'name="transaction" value="([^"]+)"', prompt.text)
        assert transaction is not None
        consent = client.post(
            "/oidc/v1/consent",
            data={
                "transaction": transaction[1],
                "decision": "allow",
                "subject": "alice",
            },
        )
        assert consent.status_code == 302
        code = parse_qs(urlsplit(consent.headers["location"]).query)
        tokens = client.post(
            "/oidc/v1/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "browser",
                "redirect_uri": callback,
                "code": code["code"][0],
                "code_verifier": verifier,
            },
        ).json()
        assert tokens["id_token"]
        who = client.get(
            "/api/2.0/preview/scim/v2/Me",
            headers={
                "Authorization": "Bearer " + tokens["access_token"],
            },
        )
        assert who.status_code == 200
        assert who.json()["userName"] == "alice"
        revoke = client.post(
            "/_semblance/oauth/revoke",
            data={
                "client_id": "browser",
                "token": tokens["access_token"],
            },
        )
        assert revoke.status_code == 200
        assert (
            client.get(
                "/api/2.0/preview/scim/v2/Me",
                headers={
                    "Authorization": "Bearer " + tokens["access_token"],
                },
            ).status_code
            == 401
        )

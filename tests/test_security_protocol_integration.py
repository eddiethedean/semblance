"""Exercise the same opt-in HTTP protocol policy through the three app factories."""

from __future__ import annotations

import ssl
from base64 import b64encode
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    SecurityPolicy,
    SecurityProfile,
)
from semblance.security_controls import (
    Controls,
    Cors,
    RequestLimits,
    TLSConfig,
    certificate_credential,
)
from semblance.security_signing import HTTPMessageSignatures, SignatureKeys, SigningKey
from tests.test_security_controls import _serve_tls, _test_certificates, _tls_get


class Empty(BaseModel):
    pass


class Probe(BaseModel):
    answer: str


def _app(
    implementation: str, profile: SecurityProfile | None, *, token: str | None = None
) -> tuple[FastAPI, str]:
    if implementation == "core-annotated":
        assert profile is not None and profile.default is not None
        operation = "GET /probe"
        profile = replace(profile, operations={operation: profile.default})
        api = SemblanceAPI(security_profile=profile)

        @api.get("/probe", dependencies=[Depends(profile.require(operation))])
        def probe() -> Probe:
            raise AssertionError("declaration called")

        return api.as_fastapi(), "/probe"
    if implementation == "core":
        api = SemblanceAPI(security_profile=profile)
        api.get(
            "/probe",
            input=Empty,
            output=Probe,
            bearer_tokens=(token,) if token else None,
        )(lambda: None)
        return api.as_fastapi(), "/probe"
    auth = "strict" if profile is None else "optional"
    if implementation == "databricks":
        adapter = pytest.importorskip("semblance_databricks")
        config = adapter.DatabricksMockConfig(
            security=profile,
            auth=auth,
            tokens=(adapter.TokenGrant(token, subject="client"),) if token else (),
        )
        return adapter.DatabricksMock(
            config
        ).load_bundled_fixture().as_fastapi(), "/api/2.1/clusters/list"
    adapter = pytest.importorskip("semblance_foundry")
    config = adapter.FoundryMockConfig(
        security=profile,
        auth=auth,
        tokens=(adapter.TokenGrant(token, subject="client"),) if token else (),
    )
    return adapter.FoundryMock(
        config
    ).load_bundled_fixture().as_fastapi(), "/api/v2/ontologies"


@pytest.mark.parametrize(
    ("implementation", "profiled"),
    [
        (name, profiled)
        for name in ("core", "databricks", "foundry")
        for profiled in (False, True)
    ]
    + [("core-annotated", True)],
)
def test_shared_bearer_header_grammar(implementation: str, profiled: bool) -> None:
    token = "fixture-token"
    profile = None
    app_token: str | None = token
    if profiled:
        if implementation in {"core", "core-annotated"}:
            scheme = CredentialScheme(
                "bearer", credentials=(FixtureCredential("fixture", "client", token),)
            )
            app_token = None
        else:
            scheme = CredentialScheme("oauth")
        profile = SecurityProfile(
            principals={"client": Principal("client")},
            schemes={"access": scheme},
            default=SecurityPolicy(requirements=(("access",),)),
        )
    app, path = _app(implementation, profile, token=app_token)
    header = b"authorization"
    with TestClient(app) as client:
        for value in (b"Bearer fixture-token", b" \tBeArEr   fixture-token\t "):
            assert client.get(path, headers=[(header, value)]).status_code == 200

        for values, challenge in (
            ((), "Bearer"),
            ((b"",), "Bearer"),
            ((b"Bearer   ",), 'Bearer error="invalid_token"'),
            ((b"Bearer\tfixture-token",), 'Bearer error="invalid_token"'),
            ((b"Bearer \xa0fixture-token",), 'Bearer error="invalid_token"'),
            ((b"Bearer fixture-token extra",), 'Bearer error="invalid_token"'),
            (
                (b"Bearer fixture-token, Bearer fixture-token",),
                'Bearer error="invalid_token"',
            ),
            ((b"Bearer fixture-token", b"Bearer fixture-token"), "Bearer"),
        ):
            response = client.get(path, headers=[(header, value) for value in values])
            assert response.status_code == 401
            assert response.headers.get("www-authenticate") == (
                challenge if profiled else None
            )
            body = response.json()
            if implementation == "databricks":
                assert body["error_code"] == "UNAUTHENTICATED"
            elif implementation == "foundry":
                assert body["errorCode"] == "UNAUTHORIZED"
            else:
                assert body == {
                    "detail": "Authentication required or invalid"
                    if profiled
                    else "Unauthorized"
                }
            assert token not in response.text


@pytest.mark.parametrize("implementation", ["core", "core-annotated"])
def test_core_basic_header_grammar(implementation: str) -> None:
    profile = SecurityProfile(
        principals={"client": Principal("client")},
        schemes={
            "access": CredentialScheme(
                "basic",
                credentials=(
                    FixtureCredential(
                        "fixture", "client", "local-only", username="client"
                    ),
                ),
            )
        },
        default=SecurityPolicy(requirements=(("access",),)),
    )
    app, path = _app(implementation, profile)
    encoded = b64encode(b"client:local-only")
    header = b"authorization"
    with TestClient(app) as client:
        assert (
            client.get(path, headers=[(header, b"bAsIc   " + encoded)]).status_code
            == 200
        )
        for values in (
            (),
            (b"",),
            (b"Basic",),
            (b"Basic\t" + encoded,),
            (b"Basic\xa0" + encoded,),
            (b"Basic " + encoded, b"Basic " + encoded),
        ):
            response = client.get(path, headers=[(header, value) for value in values])
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == 'Basic realm="semblance"'
            assert encoded not in response.content


@pytest.mark.parametrize(
    "implementation", ["core", "core-annotated", "databricks", "foundry"]
)
def test_shared_signatures_and_gateway_policy(implementation: str) -> None:
    pytest.importorskip("http_message_signatures")
    proof = HTTPMessageSignatures(
        SignatureKeys((SigningKey("fixture-client", b"test-fixture-signature"),)),
        clock=lambda: 1_800_000_000.0,
    )
    origin = "https://local-app.test"
    profile = SecurityProfile(
        principals={"client": Principal("client", kind="service")},
        schemes={
            "http-signature": CredentialScheme(
                "signature",
                verifier=proof.credential({"fixture-client": "client"}),
            )
        },
        default=SecurityPolicy(requirements=(("http-signature",),)),
        controls=Controls(
            limits=RequestLimits(header_bytes=1400),
            cors=Cors(
                (origin,), headers=("signature", "signature-input", "content-digest")
            ),
        ),
    )
    app, path = _app(implementation, profile)
    with TestClient(app, base_url="https://mock.test") as client:
        options = client.options(
            path, headers={"Origin": origin, "Access-Control-Request-Method": "GET"}
        )
        assert options.headers["access-control-allow-origin"] == origin
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-Filler": "x" * 1500}).status_code == 431
        headers = proof.sign(
            "GET", f"https://mock.test{path}", {}, b"", "fixture-client"
        )
        assert client.get(path, headers=headers).status_code == 200
        assert client.get(path, headers=headers).status_code == 409


@pytest.mark.parametrize(
    "implementation", ["core", "core-annotated", "databricks", "foundry"]
)
def test_shared_mtls_maps_a_verified_peer(implementation: str, tmp_path: Path) -> None:
    ca, cert, key, clients = _test_certificates(tmp_path)
    client_certificate, _ = clients["valid"]
    fingerprint = sha256(
        ssl.PEM_cert_to_DER_cert(client_certificate.read_text())
    ).hexdigest()
    profile = SecurityProfile(
        principals={"client": Principal("client", kind="service")},
        schemes={
            "mtls": CredentialScheme(
                "mtls", verifier=certificate_credential({fingerprint: "client"})
            )
        },
        default=SecurityPolicy(requirements=(("mtls",),)),
    )
    app, path = _app(implementation, profile)
    tls = TLSConfig(str(cert), str(key), str(ca), require_client_certificate=True)
    with _serve_tls(app, tls) as address:
        assert b" 200 " in _tls_get(address, ca, clients["valid"], path)

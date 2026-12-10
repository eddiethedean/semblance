"""Exercise the same opt-in HTTP protocol policy through the three app factories."""

from __future__ import annotations

import ssl
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.security import (
    CredentialScheme,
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


def _app(implementation: str, profile: SecurityProfile) -> tuple[FastAPI, str]:
    if implementation == "core":
        api = SemblanceAPI(security_profile=profile)
        api.get("/probe", input=Empty, output=Probe)(lambda: None)
        return api.as_fastapi(), "/probe"
    if implementation == "databricks":
        adapter = pytest.importorskip("semblance_databricks")
        config = adapter.DatabricksMockConfig(security=profile)
        return adapter.DatabricksMock(
            config
        ).load_bundled_fixture().as_fastapi(), "/api/2.1/clusters/list"
    adapter = pytest.importorskip("semblance_foundry")
    config = adapter.FoundryMockConfig(security=profile)
    return adapter.FoundryMock(
        config
    ).load_bundled_fixture().as_fastapi(), "/api/v2/ontologies"


@pytest.mark.parametrize("implementation", ["core", "databricks", "foundry"])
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


@pytest.mark.parametrize("implementation", ["core", "databricks", "foundry"])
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

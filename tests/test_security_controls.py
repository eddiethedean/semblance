"""Contract checks for the shared gateway, sessions, and transport controls."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from semblance.security_controls import (
    ControlDenied,
    Controls,
    ControlsRuntime,
    Cors,
    Quota,
    RequestLimits,
    SessionCookie,
    TLSConfig,
    TrustedProxy,
    certificate_fingerprint,
)


@dataclass
class Clock:
    now: float = 500

    def __call__(self) -> float:
        return self.now


def test_gateway_bounds_body_and_cors_before_handler() -> None:
    app = FastAPI()
    controls = ControlsRuntime(
        Controls(
            limits=RequestLimits(
                body_bytes=8,
                path_bytes=15,
                query_bytes=5,
                content_types=("application/json",),
            ),
            cors=Cors(
                ("https://mock-client.test",),
                methods=("POST",),
                headers=("content-type",),
                credentials=True,
            ),
        ),
    )
    controls.wrap(
        app,
        formatter=lambda _request, exc: JSONResponse(
            {"error_code": exc.reason}, status_code=exc.status, headers=exc.headers
        ),
    )
    observed: list[bytes] = []

    @app.post("/check")
    async def check(request: Request) -> dict[str, bool]:
        observed.append(await request.body())
        return {"ok": True}

    with TestClient(app) as client:
        origin = {"Origin": "https://mock-client.test"}
        assert (
            client.options(
                "/check", headers={**origin, "Access-Control-Request-Method": "POST"}
            ).headers["access-control-allow-origin"]
            == "https://mock-client.test"
        )
        assert (
            client.options(
                "/check",
                headers={
                    "Origin": "https://elsewhere.test",
                    "Access-Control-Request-Method": "POST",
                },
            ).status_code
            == 400
        )
        assert client.post("/check?abcdef", json={}).status_code == 414
        assert client.post("/path/longer/than/budget", json={}).status_code == 414
        assert client.post("/check", content=b"x").status_code == 415

        def stream() -> list[bytes]:
            return [b"{", b" " * 9, b"}"]

        response = client.post(
            "/check",
            content=iter(stream()),
            headers={**origin, "Content-Type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json() == {"error_code": "body_too_large"}
        assert response.headers["access-control-allow-origin"] == origin["Origin"]
        assert client.post("/check", json={}).status_code == 200
    assert observed == [b"{}"]


def test_quota_and_proxy_boundary() -> None:
    clock = Clock()
    controls = ControlsRuntime(
        Controls(
            ip_allow=("192.0.2.0/24",),
            proxy=TrustedProxy(("127.0.0.0/8",)),
            quotas=(
                Quota(2, window=10, key="subject", operations=("run", "list")),
                Quota(10, window=10, key="ip", before_authentication=True),
            ),
        ),
        clock=clock,
    )
    app = FastAPI()
    controls.wrap(app)

    @app.get("/status")
    async def status(request: Request, subject: str, operation: str) -> Response:
        try:
            await controls.guard(request, operation)
            controls.throttle(request, operation, subject=subject)
        except ControlDenied as ex:
            return JSONResponse(
                {"reason": ex.reason}, status_code=ex.status, headers=ex.headers
            )
        return Response(status_code=204)

    with TestClient(app, client=("198.51.100.3", 30)) as outside:
        assert (
            outside.get(
                "/status?subject=alice&operation=run",
                headers={"X-Forwarded-For": "192.0.2.5"},
            ).status_code
            == 403
        )
    with TestClient(app, client=("127.0.0.1", 31)) as client:
        headers = {"X-Forwarded-For": "203.0.113.5, 192.0.2.6, 127.0.0.7"}
        assert (
            client.get(
                "/status?subject=alice&operation=run", headers=headers
            ).status_code
            == 204
        )
        assert (
            client.get(
                "/status?subject=alice&operation=list", headers=headers
            ).status_code
            == 204
        )
        denied = client.get("/status?subject=alice&operation=run", headers=headers)
        assert denied.status_code == 429
        assert denied.headers["retry-after"] == "10"
        assert denied.headers["x-ratelimit-remaining"] == "0"
        assert (
            client.get("/status?subject=bob&operation=run", headers=headers).status_code
            == 204
        )
        clock.now += 10
        assert (
            client.get(
                "/status?subject=alice&operation=run", headers=headers
            ).status_code
            == 204
        )


def test_opaque_session_requires_csrf_and_expires() -> None:
    clock = Clock()
    controls = ControlsRuntime(Controls(session=SessionCookie(ttl=10)), clock=clock)
    sessions = controls.sessions
    assert sessions is not None
    app = FastAPI()
    controls.wrap(app)
    issued = sessions.create("alice")
    assert issued.token not in repr(issued)
    assert issued.csrf_token not in repr(issued)

    @app.get("/fixture")
    def cookie() -> Response:
        response = Response()
        sessions.set_cookie(response, issued)
        return response

    @app.post("/protected")
    def protected(request: Request) -> Response:
        try:
            observed = sessions.verify(request)
        except ControlDenied as ex:
            return Response(status_code=ex.status)
        return Response(status_code=200 if observed else 401)

    with TestClient(app, base_url="https://testserver") as client:
        cookie_header = client.get("/fixture").headers["set-cookie"]
        assert "HttpOnly" in cookie_header and "Secure" in cookie_header
        assert "SameSite=lax" in cookie_header
        assert client.post("/protected").status_code == 403
        headers = {"X-CSRF-Token": issued.csrf_token}
        assert client.post("/protected", headers=headers).status_code == 200
        clock.now += 10
        assert client.post("/protected", headers=headers).status_code == 401


def _test_certificates(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, tuple[Path, Path]]]:
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(UTC)

    def produce(
        name: str,
        *,
        authority: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None = None,
        expired: bool = False,
        is_server: bool = False,
    ) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey, Path, Path]:
        private_key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        is_ca = authority is None
        issuer, sign_with = authority if authority is not None else (None, private_key)
        spec = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject if issuer is None else issuer.subject)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=2))
            .not_valid_after(now + timedelta(days=-1 if expired else 1))
            .add_extension(
                x509.BasicConstraints(ca=is_ca, path_length=None), critical=True
            )
        )
        if not is_ca:
            purpose = (
                ExtendedKeyUsageOID.SERVER_AUTH
                if is_server
                else ExtendedKeyUsageOID.CLIENT_AUTH
            )
            spec = spec.add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
            if is_server:
                spec = spec.add_extension(
                    x509.SubjectAlternativeName([x509.DNSName("server")]),
                    critical=False,
                )
        certificate = spec.sign(sign_with, hashes.SHA256())
        crt_file = tmp_path / f"{name}.crt"
        key_file = tmp_path / f"{name}.key"
        crt_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return certificate, private_key, crt_file, key_file

    ca, key, authority_file, _ = produce("test-ca")
    other_ca, other_key, _, _ = produce("other-ca")
    _, _, server_file, server_key = produce(
        "server", authority=(ca, key), is_server=True
    )
    credentials: dict[str, tuple[Path, Path]] = {}
    for name, issuer in (
        ("valid", (ca, key)),
        ("expired", (ca, key)),
        ("untrusted", (other_ca, other_key)),
    ):
        _, _, cert, private = produce(name, authority=issuer, expired=name == "expired")
        credentials[name] = (cert, private)
    return authority_file, server_file, server_key, credentials


@contextmanager
def _serve_tls(app: FastAPI, tls: TLSConfig) -> Iterator[tuple[str, int]]:
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                loop="asyncio",
                ws="none",
                log_level="warning",
                **tls.uvicorn_options(),
            )
        )
        worker = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while (
                not server.started and worker.is_alive() and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert server.started
            yield host, port
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive()


def _tls_get(
    address: tuple[str, int],
    ca: Path,
    credentials: tuple[Path, Path] | None,
    path: str = "/",
) -> bytes:
    ctx = ssl.create_default_context(cafile=str(ca))
    if credentials is not None:
        cert, key = credentials
        ctx.load_cert_chain(str(cert), str(key))
    with (
        socket.create_connection(address, timeout=2) as raw,
        ctx.wrap_socket(raw, server_hostname="server") as connection,
    ):
        connection.sendall(
            f"GET {path} HTTP/1.1\r\nHost: server\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
        )
        return connection.recv(4096)


def test_mtls_handshake_and_verified_fingerprint(tmp_path: Path) -> None:
    ca, server_cert, server_key, credentials = _test_certificates(tmp_path)
    tls = TLSConfig(
        str(server_cert), str(server_key), str(ca), require_client_certificate=True
    )
    observed: list[str | None] = []
    app = FastAPI()

    @app.get("/")
    def secure(request: Request) -> Response:
        observed.append(certificate_fingerprint(request))
        return Response(status_code=204)

    with _serve_tls(app, tls) as address:
        assert b" 204 " in _tls_get(address, ca, credentials["valid"])
        for kind in ("absent", "expired", "untrusted"):
            try:
                # TLS libraries may report a rejected handshake as EOF on read.
                assert _tls_get(address, ca, credentials.get(kind)) == b""
            except OSError:
                pass
        assert len(observed) == 1
        assert observed[0] and len(observed[0]) == 64


def test_explicit_login_quota_applies_once_even_without_security_policy() -> None:
    app = FastAPI()
    controls = ControlsRuntime(
        Controls(
            quotas=(
                Quota(
                    2,
                    operations=("POST /login", "POST /token"),
                    before_authentication=True,
                ),
            )
        ),
        clock=Clock(),
    )
    controls.wrap(app)

    @app.post("/login")
    async def login(request: Request) -> Response:
        await controls.guard(request, "POST /login")
        return Response(status_code=204)

    @app.post("/token")
    def token() -> Response:
        return Response(status_code=204)

    with TestClient(app) as client:
        for path in ("/login", "/token"):
            assert client.post(path).status_code == 204
            assert client.post(path).status_code == 204
            assert client.post(path).status_code == 429

"""Run the local invoices scenario against the example on port 8000."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:8000"
CALLBACK = "http://127.0.0.1:9000/callback"


def request(
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    data: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
) -> tuple[int, Any]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(data).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        payload = urlencode(form).encode()
    call = Request(f"{BASE}{path}", payload, headers=headers, method=method)
    try:
        with urlopen(call, timeout=5) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except HTTPError as exc:
        with exc:
            content = exc.read()
            return exc.code, json.loads(content) if content else None


def seed() -> None:
    for tenant, amount in (("blue", 37), ("red", 45)):
        status, tokens = request(
            "/oauth/token",
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": f"{tenant}-seed",
                "client_secret": "local-test-secret",
                "scope": "invoices:write",
            },
        )
        assert status == 200, f"Fixture service sign-in returned {status}"
        status, _ = request(
            "/invoices",
            method="POST",
            token=tokens["access_token"],
            data={
                "id": f"{tenant}-invoice",
                "tenant": tenant,
                "amount": amount,
                "internal_reference": f"{tenant} internal fixture",
            },
        )
        assert status == 200, f"Fixture seed returned {status}"


def sign_in() -> dict[str, Any]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    result: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path != "/callback" or params.get("state") != [state]:
                self.send_error(400)
                return
            if "code" in params:
                result["code"] = params["code"][0]
            else:
                result["error"] = params.get("error", ["missing_code"])[0]
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to the terminal to see the scenario.")

        def log_message(self, format: str, *args: Any) -> None:
            # Callback URLs contain short-lived authorization codes.
            return

    query = urlencode(
        {
            "client_id": "invoice-browser",
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "scope": "invoices:read offline_access",
            "state": state,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
    )
    address = f"{BASE}/oauth/authorize?{query}"
    with HTTPServer(("127.0.0.1", 9000), Callback) as server:
        print("Sign in as alice with hello-alice, then choose Allow.")
        print(address)
        webbrowser.open(address)
        server.timeout = 120
        server.handle_request()
    assert "code" in result, f"Authorization failed ({result.get('error', 'timeout')})"
    status, tokens = request(
        "/oauth/token",
        method="POST",
        form={
            "grant_type": "authorization_code",
            "client_id": "invoice-browser",
            "redirect_uri": CALLBACK,
            "code": result["code"],
            "code_verifier": verifier,
        },
    )
    assert status == 200, f"Code exchange returned {status}"
    return tokens


def main() -> None:
    seed()
    tokens = sign_in()
    access = tokens["access_token"]
    status, body = request("/invoices", token=access)
    assert (status, body) == (200, [{"id": "blue-invoice", "amount": 37}])
    print(f"{status} own tenant, projected fields {body}")
    status, _ = request("/invoices/red-invoice", token=access)
    assert status == 404
    print(f"{status} cross-tenant invoice")
    status, _ = request(
        "/invoices/blue-invoice",
        method="PATCH",
        token=access,
        data={"tenant": "blue", "amount": 999, "internal_reference": "attempt"},
    )
    assert status == 403
    print(f"{status} denied write")
    for _ in range(4):
        status, _ = request("/invoices", token=access)
    assert status == 429
    print(f"{status} subject quota")
    status, replacement = request(
        "/oauth/token",
        method="POST",
        form={
            "grant_type": "refresh_token",
            "client_id": "invoice-browser",
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert status == 200
    assert replacement["refresh_token"] != tokens["refresh_token"]
    status, _ = request(
        "/oauth/revoke",
        method="POST",
        form={
            "token": replacement["refresh_token"],
            "token_type_hint": "refresh_token",
            "client_id": "invoice-browser",
        },
    )
    assert status == 200
    status, _ = request("/invoices/blue-invoice", token=replacement["access_token"])
    assert status == 401
    print(f"{status} revoked session")


if __name__ == "__main__":
    main()

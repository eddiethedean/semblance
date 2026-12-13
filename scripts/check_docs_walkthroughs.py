"""Run rendered consumer examples with installed Semblance packages."""

from __future__ import annotations

import importlib
import json
import os
import re
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import webbrowser
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from html import unescape
from http.server import HTTPServer
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import httpx2
import pytest
import yaml
from check_docs_quickstart import CodeBlocks
from fastapi.testclient import TestClient
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def site() -> Path:
    return Path(os.environ["SEMBLANCE_DOCS_SITE"])


def snippet(site: Path, page: str, marker: str) -> str:
    matches = [
        text for text in CodeBlocks(site / page / "index.html").blocks if marker in text
    ]
    assert len(matches) == 1, f"{page}: expected one block containing {marker!r}"
    return matches[0]


def write(directory: Path, filename: str, text: str) -> Path:
    path = directory / filename
    path.write_text(text, encoding="utf-8")
    return path


def command(text: str) -> list[str]:
    return shlex.split(text.replace("\\\n", " "))


def run(args: list[str], cwd: Path) -> str:
    executable = shutil.which(args[0])
    assert executable, f"Missing command {args[0]}"
    return subprocess.run(
        [executable, *args[1:]],
        cwd=cwd,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        timeout=30,
    ).stdout


@contextmanager
def server(args: list[str], cwd: Path, port: int) -> Iterator[None]:
    with subprocess.Popen(args, cwd=cwd) as process:
        try:
            deadline = monotonic() + 15
            while monotonic() < deadline:
                assert process.poll() is None, f"Server exited: {args}"
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    sleep(0.05)
            else:
                pytest.fail(f"Server never started: {args}")
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def curl(line: str, cwd: Path) -> tuple[int, object]:
    args = command(line)
    assert args[0] == "curl"
    assert any(arg.startswith("http://127.0.0.1:") for arg in args)
    args = [arg for arg in args if arg != "-i"]
    text = run(
        [*args, "--silent", "--show-error", "--write-out", "\n%{http_code}"], cwd
    )
    body, status = text.rsplit("\n", 1)
    return int(status), json.loads(body) if body else None


def app_file(site: Path, tmp_path: Path) -> Path:
    return write(
        tmp_path, "app.py", snippet(site, "guides/getting-started", "class UserQuery")
    )


def test_readme_per_request_seed(site: Path, tmp_path: Path) -> None:
    starter = snippet(site, "guides/getting-started", "class UserQuery")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = [
        block.split("\n```", maxsplit=1)[0] for block in readme.split("```python\n")[1:]
    ]
    test_source = next(block for block in blocks if "def test_users():" in block)
    write(tmp_path, "app.py", starter)
    write(tmp_path, "test_app.py", test_source)
    test_command = [sys.executable, "-m", "pytest", "-q", "test_app.py"]
    run(test_command, tmp_path)

    recipe = next(
        block for block in blocks if block.startswith("class SeededUserQuery(")
    )
    seeded_request = next(
        block
        for block in blocks
        if block.startswith("response = client.get(") and '"seed": 42' in block
    )
    original_request = next(
        line.strip()
        for line in test_source.splitlines()
        if line.lstrip().startswith("response = client.get(")
    )
    write(
        tmp_path, "test_app.py", test_source.replace(original_request, seeded_request)
    )
    before_api, _ = starter.split("api = SemblanceAPI(", maxsplit=1)
    source = before_api + recipe + "\napp = api.as_fastapi()\n"
    app = write(tmp_path, "app.py", source)
    run(test_command, tmp_path)
    namespace = runpy.run_path(str(app))
    with TestClient(namespace["app"]) as client:
        first = client.get("/users?seed=42")
        same = client.get("/users?seed=42")
        different = client.get("/users?seed=43")
        assert first.status_code == same.status_code == different.status_code == 200
        assert first.json() == same.json()
        assert first.json()[0]["created_at"] != different.json()[0]["created_at"]
        assert client.get("/users").status_code == 422


def test_testing_and_retry_guides(site: Path, tmp_path: Path) -> None:
    app_file(site, tmp_path)
    files = {
        "conftest.py": ("guides/testing", "def client("),
        "seeded.py": ("guides/testing", "class Query("),
        "test_properties.py": ("guides/testing", "def test_many_names"),
        "test_plugin.py": ("guides/testing", "def test_seeded_users"),
        "resilience.py": (
            "guides/simulation-options",
            "from semblance import ScenarioStep",
        ),
        "test_retry.py": ("guides/simulation-options", "def test_client_recovers"),
    }
    for filename, (page, marker) in files.items():
        write(tmp_path, filename, snippet(site, page, marker))
    run([sys.executable, "seeded.py"], tmp_path)
    output = run([sys.executable, "-m", "pytest", "-q", "--color=no"], tmp_path)
    assert "3 passed" in output, output


def test_cli_exports(site: Path, tmp_path: Path) -> None:
    app_file(site, tmp_path)
    for marker in ("-o openapi.json --examples", "export fixtures app:api"):
        block = snippet(site, "guides/cli", marker)
        line = next(line for line in block.splitlines() if marker in line)
        run(command(line), tmp_path)
    schema = json.loads((tmp_path / "openapi.json").read_text())
    example = schema["paths"]["/users"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["example"]
    fixtures = json.loads((tmp_path / "fixtures/users_GET.json").read_text())
    assert fixtures == example
    assert len(fixtures) == 2
    assert all(row["name"] == "alice" and row["created_at"] for row in fixtures)


def test_fixture_request_file_disables_legacy_fallback(
    site: Path, tmp_path: Path
) -> None:
    app = app_file(site, tmp_path)
    legacy_route = """
class PathId(BaseModel):
    id: int = 0


@api.get("/users/{id}", input=PathId, output=PathId)
def get_user():
    pass


"""
    app.write_text(
        app.read_text(encoding="utf-8").replace(
            "app = api.as_fastapi()", legacy_route + "app = api.as_fastapi()"
        ),
        encoding="utf-8",
    )
    export = command(snippet(site, "guides/cli", "export fixtures app:api -o fixtures"))
    run(export, tmp_path)
    legacy_fixture = tmp_path / "fixtures/users_id_GET.json"
    assert legacy_fixture.is_file()

    requests = {"GET /users": {"query": {"name": "bob"}}}
    write(tmp_path, "requests.json", json.dumps(requests))
    export_with_requests = [*export, "--requests", "requests.json"]
    result = subprocess.run(
        export_with_requests,
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "GET /users/{id}: missing path parameter 'id'" in result.stderr
    assert not legacy_fixture.exists()
    users = json.loads((tmp_path / "fixtures/users_GET.json").read_text())
    assert users[0]["name"] == "bob"
    assert (tmp_path / "fixtures/openapi.json").is_file()

    requests["GET /users/{id}"] = {"path": {"id": "42"}}
    write(tmp_path, "requests.json", json.dumps(requests))
    run(export_with_requests, tmp_path)
    assert legacy_fixture.is_file()


def test_signature_property_walkthrough(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/route-signatures", "class Order(BaseModel)")
    write(tmp_path, "orders.py", source)
    test_source = snippet(site, "guides/testing", "def test_orders(")
    write(tmp_path, "test_orders.py", test_source)
    result = run([sys.executable, "-m", "pytest", "-q", "test_orders.py"], tmp_path)
    assert "1 passed" in result, result


def test_cookbook_pagination(site: Path, tmp_path: Path) -> None:
    starter = snippet(site, "guides/getting-started", "class UserQuery")
    before_route, _ = starter.split('@api.get("/users"', maxsplit=1)
    recipe = snippet(site, "guides/cookbook", "class UserListQuery")
    source = before_route + recipe + "\napp = api.as_fastapi()\n"
    path = write(tmp_path, "app.py", source)
    run(["semblance", "validate", "app:api"], tmp_path)
    with TestClient(runpy.run_path(str(path))["app"]) as client:
        response = client.get("/users", params={"limit": 1, "offset": 1})
        assert response.status_code == 200
        page = response.json()
        assert page["total"] >= 2
        assert page["limit"] == page["offset"] == 1
        (user,) = page["items"]
        assert user["name"] == "alice"
        assert datetime.fromisoformat(user["created_at"]).year == 2024
        assert client.get("/users?limit=51").status_code == 422


def test_cookbook_property_recipe(site: Path, tmp_path: Path) -> None:
    app_file(site, tmp_path)
    recipe = snippet(site, "guides/cookbook", "def test_user_contract(")
    write(tmp_path, "test_user_contract.py", recipe)
    result = run(
        [sys.executable, "-m", "pytest", "-q", "test_user_contract.py"], tmp_path
    )
    assert "1 passed" in result, result


def test_cookbook_rate_limiting(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starter = snippet(site, "guides/getting-started", "class UserQuery")
    before_route, remaining = starter.split('@api.get("/users"', maxsplit=1)
    _, after_route = remaining.split("app = api.as_fastapi()", maxsplit=1)
    recipe = snippet(site, "guides/cookbook", "rate_limit=10")
    source = before_route + recipe + "\napp = api.as_fastapi()" + after_route
    namespace = runpy.run_path(str(write(tmp_path, "app.py", source)))
    monkeypatch.setattr(
        "semblance.rate_limit.time", SimpleNamespace(monotonic=lambda: 100.0)
    )
    with TestClient(namespace["app"]) as client:
        for _ in range(10):
            response = client.get("/users", params={"limit": 3})
            assert response.status_code == 200
            assert len(response.json()) == 3
        assert client.get("/users").status_code == 429


def test_signature_requests_and_fixture_export(site: Path, tmp_path: Path) -> None:
    page = "guides/route-signatures"
    app = snippet(site, page, "class Order(BaseModel)")
    write_routes = snippet(site, page, "class OrderInput")
    source = app.replace(
        "app = api.as_fastapi()", write_routes + "\napp = api.as_fastapi()"
    )
    path = write(tmp_path, "orders.py", source)
    with TestClient(runpy.run_path(str(path))["app"]) as client:
        assert len(client.get("/orders?limit=3").json()) == 3
        assert client.get("/orders?limit=0").status_code == 422
        body = {"sku": "widget-01"}
        assert client.post("/orders", json={"item": body}).status_code == 201
        assert client.post("/orders", json=body).status_code == 422
        deleted = client.delete("/orders/42")
        assert deleted.status_code == 204
        assert not deleted.content
    cli_page = "guides/cli"
    samples = snippet(site, cli_page, '"POST /orders"')
    write(tmp_path, "orders-requests.json", samples)
    export = snippet(site, cli_page, "--requests orders-requests.json")
    run(command(export), tmp_path)
    fixtures = tmp_path / "order-fixtures"
    assert sorted(path.name for path in fixtures.iterdir()) == [
        "openapi.json",
        "orders_GET.json",
        "orders_POST.json",
    ]
    assert set(json.loads((fixtures / "orders_POST.json").read_text())) == {
        "order_id",
        "status",
    }


def test_policy_fixture_export(site: Path, tmp_path: Path) -> None:
    page = "guides/cli"
    samples = snippet(site, page, '"GET /orders/{order_id}/status"')
    command_block = snippet(site, page, "--requests policy-requests.json")
    fixtures = tmp_path / "policy-fixtures"
    args = command(command_block)
    args[args.index("policy-requests.json")] = str(
        write(tmp_path, "policy-requests.json", samples)
    )
    args[args.index("policy-fixtures")] = str(fixtures)
    run(args, ROOT)
    order = json.loads((fixtures / "orders_order_id_status_GET.json").read_text())
    assert order["order_id"] == 42
    assert set(order) == {"order_id", "status"}


def test_stateful_guide(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/stateful-mode", "class EmptyQuery")
    namespace = runpy.run_path(str(write(tmp_path, "stateful.py", source)))
    with TestClient(namespace["api"].as_fastapi()) as client:
        assert client.post("/users", json={"id": 101, "name": "alice"}).json() == {
            "id": 101,
            "name": "alice",
        }
        assert client.get("/users/101").json() == {"id": 101, "name": "alice"}
        assert client.put("/users/101", json={"name": "bob"}).json()["name"] == "bob"
        assert (
            client.patch("/users/101", json={"name": "robert"}).json()["name"]
            == "robert"
        )
        assert client.delete("/users/101").status_code == 204
        assert client.get("/users/101").status_code == 404
        assert client.get("/users").json() == []


@pytest.mark.parametrize("explicit_status", [False, True])
def test_stateful_post_identity(
    site: Path, tmp_path: Path, explicit_status: bool
) -> None:
    source = snippet(site, "guides/stateful-mode", "class EmptyQuery")
    if explicit_status:
        before, rest = source.split('@api.post("/users"', maxsplit=1)
        _, after = rest.split('@api.get("/users"', maxsplit=1)
        replacement = snippet(site, "guides/stateful-mode", "status_code=201")
        source = before + replacement + '\n\n@api.get("/users"' + after
    namespace = runpy.run_path(str(write(tmp_path, "stateful.py", source)))
    with TestClient(namespace["api"].as_fastapi()) as client:
        user = {"id": 101, "name": "alice"}
        first = client.post("/users", json=user)
        second = client.post("/users", json=user)
        assert (first.status_code, second.status_code) == (
            (201, 409) if explicit_status else (200, 200)
        )
        if explicit_status:
            assert client.get("/users").json() == [user]


def test_pagination_guide(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/pagination", "class TokenQuery")
    namespace = runpy.run_path(str(write(tmp_path, "pages.py", source)))
    with TestClient(namespace["api"].as_fastapi()) as client:
        assert client.get("/users").json() == {
            "items": [{"name": "a"}],
            "next_page_token": "p2",
        }
        assert client.get("/users?page_token=p2").json() == {
            "items": [{"name": "b"}],
            "next_page_token": None,
        }


def test_mount_and_combined_simulation_guides(site: Path, tmp_path: Path) -> None:
    app = app_file(site, tmp_path)
    mounted = snippet(site, "guides/cookbook", "api.mount_into(parent")
    app.write_text(app.read_text(encoding="utf-8") + "\n" + mounted, encoding="utf-8")
    source = snippet(site, "guides/simulation-options", "class StatusQuery")
    write(tmp_path, "combined.py", source)
    run(
        [
            sys.executable,
            "-c",
            """
from fastapi.testclient import TestClient
from app import parent
from combined import api

with TestClient(parent) as client:
    response = client.get("/mock/users?name=alice")
    assert response.status_code == 200
    assert len(response.json()) == 2

with TestClient(api.as_fastapi()) as client:
    response = client.get("/users?status=active&seed=42")
    assert response.status_code == 200
    assert len(response.json()) == 5
    assert all(row["status"] == "active" for row in response.json())
""",
        ],
        tmp_path,
    )


def test_capper_guide(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/realistic-data", "class CustomerQuery")
    namespace = runpy.run_path(str(write(tmp_path, "realistic.py", source)))
    with TestClient(namespace["api"].as_fastapi()) as client:
        first = client.get("/customer?segment=enterprise&seed=42")
        second = client.get("/customer?segment=enterprise&seed=42")
    assert first.status_code == second.status_code == 200
    customer = first.json()
    assert customer == second.json()
    assert customer["segment"] == "enterprise"
    assert "@" in customer["email"]
    assert all(customer[key] for key in ("name", "company", "city"))


def test_security_profile_guide(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/security", "class Record")
    namespace = runpy.run_path(str(write(tmp_path, "protected.py", source)))
    with TestClient(namespace["app"]) as client:
        assert client.get("/records").status_code == 401
        result = client.get("/records", headers={"X-Fixture-Key": "fixture-only"})
    assert result.status_code == 200
    assert isinstance(result.json()["value"], str)


def test_oauth_guide(site: Path, tmp_path: Path) -> None:
    source = snippet(site, "guides/oauth", "issuer = OAuthEngine(\n    clients=")
    namespace = runpy.run_path(str(write(tmp_path, "oauth_demo.py", source)))
    with TestClient(namespace["app"]) as client:
        assert client.get("/items").status_code == 401
        response = client.post(
            "/oauth/token",
            data={"grant_type": "client_credentials"},
            auth=("local-service", "example-secret"),
        )
        assert response.status_code == 200
        token = response.json()["access_token"]
        items = client.get("/items", headers={"Authorization": f"Bearer {token}"})
    assert items.status_code == 200


def test_signature_oauth_walkthrough(site: Path) -> None:
    page = "guides/route-signatures"
    startup = snippet(site, page, "semblance run examples.route_signatures.app:app")
    token_curl = snippet(site, page, "orders-client:local-secret")
    order_curl = snippet(site, page, "Authorization: Bearer <access_token>")
    with server(command(startup), ROOT, 8000):
        status, _ = curl("curl http://127.0.0.1:8000/orders/42/status", ROOT)
        assert status == 401
        status, token = curl(token_curl, ROOT)
        assert status == 200
        status, order = curl(
            order_curl.replace("<access_token>", token["access_token"]), ROOT
        )
        assert status == 200
        assert order["order_id"] == 42
        result = run([sys.executable, "-m", "examples.route_signatures.client"], ROOT)
        assert "'order_id': 42" in result


@pytest.mark.parametrize("app", ["simulated_app", "native_app"])
def test_signature_policy_walkthrough(site: Path, app: str) -> None:
    page = "guides/route-signatures"
    startup = snippet(site, page, "examples.route_signatures.policy_app:")
    start = next(line for line in startup.splitlines() if line.endswith(":" + app))
    request = snippet(site, page, "X-Order-Key: fixture-reader")
    with server(command(start), ROOT, 8000):
        status, order = curl(request, ROOT)
    assert status == 200
    assert order["order_id"] == 42
    assert set(order) == {"order_id", "status"}
    if app == "native_app":
        assert order["status"] == "ready"


@pytest.mark.parametrize(
    ("adapter", "marker", "port"),
    [
        ("foundry", "foundry = FoundryMock(", 8765),
        ("databricks", "dbx = DatabricksMock(", 8766),
    ],
)
def test_adapter_quickstarts(
    site: Path, tmp_path: Path, adapter: str, marker: str, port: int
) -> None:
    page = f"guides/{adapter}"
    source = snippet(site, page, marker)
    write(tmp_path, "quickstart.py", source)
    run([sys.executable, "quickstart.py"], tmp_path)

    fixture = snippet(
        site, "guides/fixtures", "employeeId:" if adapter == "foundry" else "cluster-1"
    )
    write(tmp_path, f"{adapter}.yaml", fixture)
    cli_block = snippet(site, "guides/fixtures", f"semblance-{adapter} validate")
    validate, serve = map(command, cli_block.strip().splitlines())
    run(validate, tmp_path)
    invalid = yaml.safe_load(fixture)
    if adapter == "foundry":
        del invalid["ontologies"][0]["objectTypes"][0]["primaryKey"]
    else:
        del invalid["clusters"][0]["cluster_name"]
    write(tmp_path, "invalid.yaml", yaml.safe_dump(invalid))
    failed = subprocess.run(
        [*validate[:-1], "invalid.yaml"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert failed.returncode != 0
    assert ("primaryKey" if adapter == "foundry" else "cluster_name") in (
        failed.stdout + failed.stderr
    )
    route = (
        "/api/v2/ontologies/acme/objects/Employee"
        if adapter == "foundry"
        else "/api/2.1/clusters/list"
    )
    with server(serve, tmp_path, port):
        status, body = curl(f"curl http://127.0.0.1:{port}{route}", tmp_path)
    assert status == 200
    if adapter == "foundry":
        row = body["data"][0]
        assert row["employeeId"] == "1"
        assert row["name"] == "Ada Lovelace"
    else:
        assert body["clusters"][0]["cluster_id"] == "cluster-1"


def test_foundry_sdk(site: Path, tmp_path: Path) -> None:
    page = "guides/foundry"
    write(tmp_path, "foundry_local.py", snippet(site, page, "mock = FoundryMock"))
    write(tmp_path, "check_foundry.py", snippet(site, page, "from foundry_sdk import"))
    args = command(snippet(site, page, "uvicorn foundry_local:app"))
    with server(args, tmp_path, 8765):
        assert run([sys.executable, "check_foundry.py"], tmp_path).strip() == "['acme']"


def test_databricks_sdk(site: Path, tmp_path: Path) -> None:
    page = "guides/databricks"
    write(
        tmp_path,
        "check_databricks.py",
        snippet(site, page, "from databricks.sdk import"),
    )
    block = snippet(site, page, "serve --host 127.0.0.1")
    args = command(next(line for line in block.splitlines() if "serve --host" in line))
    with server(args, tmp_path, 8766):
        result = run([sys.executable, "check_databricks.py"], tmp_path)
    assert "'ingest-4'" in result


@pytest.mark.parametrize(
    ("example", "statuses"),
    [
        ("basic", [200]),
        ("pagination", [200, 200]),
        ("nested", [200]),
        ("advanced", [200, 200, 200]),
        ("stateful", [200, 200]),
        ("stateful_crud", [200, 200, 200, 200, 200, 204, 404]),
        ("put_patch_delete", [200, 200, 204, 200]),
        ("request_links", [200]),
        ("plugins", [200]),
    ],
)
def test_example_catalog(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    example: str,
    statuses: list[int],
) -> None:
    page = f"examples/{example}"
    if example == "stateful_crud":
        source = (ROOT / "examples/stateful_crud/app.py").read_text(encoding="utf-8")
    else:
        source = snippet(site, page, "\nfrom pydantic import")
    write(tmp_path, "app.py", source)

    blocks = CodeBlocks(site / page / "index.html").blocks
    requests = [
        line
        for block in blocks
        if block.lstrip().startswith("curl ")
        for line in block.replace(chr(92) + "\n", " ").strip().splitlines()
    ]
    assert len(requests) == len(statuses)
    if example == "plugins":
        monkeypatch.setenv("USER_NAME", "DocBot")

    with server(["semblance", "run", "app:api", "--port", "8000"], tmp_path, 8000):
        results = [curl(line, tmp_path) for line in requests]

    assert [status for status, _ in results] == statuses
    bodies = [body for _, body in results]
    if example == "stateful_crud":
        assert bodies[4] == [
            {"id": "user-1", "name": "alice-updated"},
            {"id": "user-2", "name": "bob"},
        ]
        assert bodies[5] is None
    elif example == "pagination":
        assert [body["total"] for body in bodies] == [3, 6]
    else:
        assert bodies[0], "Expected a response from the first documented request"


def test_error_simulation_example(site: Path, tmp_path: Path) -> None:
    page = "examples/error_simulation"
    source = snippet(site, page, "\nfrom pydantic import")
    blocks = CodeBlocks(site / page / "index.html").blocks
    requests = [block for block in blocks if block.lstrip().startswith("curl ")]
    assert len(requests) == 3
    for seed, expected, request in zip(
        (99, 1, 8), (200, 404, 503), requests, strict=True
    ):
        app = source.replace("SemblanceAPI(seed=99)", f"SemblanceAPI(seed={seed})")
        module = f"error_demo_{seed}"
        write(tmp_path, f"{module}.py", app)
        with server(
            ["semblance", "run", f"{module}:api", "--port", "8000"], tmp_path, 8000
        ):
            status, body = curl(request, tmp_path)
        assert status == expected
        if seed == 99:
            assert body and all(row["name"] == "alice" for row in body)
        else:
            assert body == {"detail": "Simulated error"}


def test_invoice_walkthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = ROOT / "examples/security_profiles"
    for name in ("app.py", "client.py"):
        shutil.copyfile(source / name, tmp_path / name)
    client = runpy.run_path(str(tmp_path / "client.py"))

    class CallbackServer(HTTPServer):
        def handle_request(self) -> None:
            self.timeout = 5
            super().handle_request()

    monkeypatch.setitem(client["main"].__globals__, "HTTPServer", CallbackServer)
    with ThreadPoolExecutor(max_workers=1) as pool:

        def sign_in_as_fixture_user(url: str) -> bool:
            with httpx2.Client(
                timeout=5, follow_redirects=False, trust_env=False
            ) as browser:
                page = browser.get(url)
                assert page.status_code == 200
                transaction = re.search(
                    r"""name=['"]transaction['"] value=['"]([^'"]+)""", page.text
                )
                if transaction is None:
                    pytest.fail("Expected a browser consent transaction")
                response = browser.post(
                    "http://127.0.0.1:8000/oauth/consent",
                    data={
                        "transaction": transaction[1],
                        "subject": "alice",
                        "password": "hello-alice",
                        "decision": "allow",
                    },
                )
                assert response.status_code == 200
                continuation = re.search(r'id="continue" href="([^"]+)"', response.text)
                assert continuation is not None, (
                    "Expected the cross-origin continuation link"
                )
                callback = unescape(continuation[1])
                assert callback.startswith("http://127.0.0.1:9000/callback?")
            callbacks.append(
                pool.submit(httpx2.get, callback, timeout=5, trust_env=False)
            )
            return True

        callbacks = []
        monkeypatch.setattr(webbrowser, "open", sign_in_as_fixture_user)
        args = [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--no-access-log",
        ]
        with server(args, tmp_path, 8000):
            client["main"]()
        assert len(callbacks) == 1
        callbacks[0].result(timeout=5).raise_for_status()


def test_rendered_custom_oauth_provider(site: Path) -> None:
    rendered = snippet(site, "examples/custom_oauth_provider", "OAuthResponseFormatter")
    example = ROOT / "examples/custom_oauth_provider/app.py"
    # The core CI slice exercises the interactive flow against this app.
    assert rendered.strip() == example.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("adapter", ["foundry", "databricks"])
def test_fixture_reference_matches_models(adapter: str) -> None:
    module = importlib.import_module(f"semblance_{adapter}.fixtures.loaders")
    models = {
        name: value
        for name, value in vars(module).items()
        if name.startswith("Fixture")
        and isinstance(value, type)
        and issubclass(value, BaseModel)
    }
    reference = ROOT / f"docs/api/{adapter}-fixtures.md"
    sections = re.split(
        r"<!-- fixture-model: (\w+) -->", reference.read_text(encoding="utf-8")
    )
    documented = dict(zip(sections[1::2], sections[2::2], strict=True))
    assert documented.keys() == models.keys()
    for name, model in models.items():
        rows = dict(
            re.findall(r"^\| `(\w+)` \| [^|]+ \| ([^|]+) \|", documented[name], re.M)
        )
        fields = {
            field.alias or key: field for key, field in model.model_fields.items()
        }
        assert rows.keys() == fields.keys(), name
        for key, field in fields.items():
            value = rows[key].strip()
            if field.is_required():
                assert value == "Required", (name, key)
            else:
                default = field.get_default(call_default_factory=True)
                if isinstance(default, BaseModel):
                    default = {}
                assert json.loads(value.strip("`")) == default, (name, key)


def test_public_exports_are_rendered(site: Path) -> None:
    pages = {
        "semblance": ("index.html", "security/index.html"),
        "semblance.oauth": ("security/index.html",),
        "semblance.oauth_http": ("security/index.html",),
        "semblance.security_controls": ("security/index.html",),
        "semblance.security_signing": ("security/index.html",),
        "semblance_foundry": ("adapters/index.html",),
        "semblance_foundry.fixtures": ("adapters/index.html",),
        "semblance_databricks": ("adapters/index.html",),
        "semblance_databricks.fixtures": ("adapters/index.html",),
    }
    for name, paths in pages.items():
        module = importlib.import_module(name)
        anchors = {
            anchor
            for path in paths
            for anchor in re.findall(
                r'id="([\w.]+)" class="doc doc-heading"',
                (site / "api" / path).read_text(encoding="utf-8"),
            )
        }
        for exported in module.__all__:
            value = getattr(module, exported)
            reference = f"{getattr(value, '__module__', name)}.{exported}"
            assert reference in anchors or f"{name}.{exported}" in anchors, reference


if __name__ == "__main__":
    env = os.environ.copy()
    env["SEMBLANCE_DOCS_SITE"] = str(Path(sys.argv[1]).resolve())
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", os.devnull, "-q", __file__],
        env=env,
        check=False,
    )
    raise SystemExit(result.returncode)

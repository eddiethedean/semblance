"""Run the published TypeScript OSDK OAuth client in Chromium."""

import importlib.util
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI

from semblance.oauth_http import OAuthLoginConfig, OAuthTestUser
from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthPublicClient, oauth

_HARNESS = Path(__file__).with_name("typescript")
_EXAMPLE_DIR = (
    Path(__file__).resolve().parents[4] / "examples" / "foundry_browser_oauth"
)
_EXAMPLE_MODULE_PATH = _EXAMPLE_DIR / "app.py"


def _load_example_module():
    spec = importlib.util.spec_from_file_location(
        "semblance_foundry_browser_oauth_example", _EXAMPLE_MODULE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def chromium_node() -> str:
    node = shutil.which("node")
    if node is None or not (_HARNESS / "node_modules" / "@osdk" / "oauth").is_dir():
        pytest.skip(
            "Install Node and run npm ci in the TypeScript compatibility directory"
        )
    return node


@pytest.mark.sdk
@pytest.mark.parametrize(
    "fixture_login", [False, True], ids=["consent", "fixture-login"]
)
def test_typescript_osdk_interactive_consent_refresh_and_sign_out(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    chromium_node: str,
    fixture_login: bool,
) -> None:
    elapsed = [0.0]
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed[0])
    bundle = tmp_path / "oauth-example.js"
    _run(chromium_node, "--bundle", str(bundle))
    example = _load_example_module()

    def create_app(origin: str) -> FastAPI:
        return example.create_app(
            origin,
            bundle_path=bundle,
            test_clock=elapsed,
            fixture_login=(
                OAuthLoginConfig((OAuthTestUser("alice", "local-test-password"),))
                if fixture_login
                else None
            ),
        )

    host = serve_foundry(create_app)
    if fixture_login:
        _run(chromium_node, "--fixture-login", f"http://{host}")
    else:
        _run(chromium_node, f"http://{host}")


@pytest.mark.sdk
def test_chromium_consent_redirects_to_registered_cross_origin_callback(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    chromium_node: str,
) -> None:
    def create_callback_app(_origin: str) -> FastAPI:
        app = FastAPI()

        @app.get("/callback")
        def receive_callback() -> dict[str, bool]:
            return {"received": True}

        return app

    callback = f"http://{serve_foundry(create_callback_app)}/callback"

    def create_mock(_origin: str) -> FastAPI:
        return FoundryMock(
            FoundryMockConfig(
                auth="strict",
                oauth_clients=(OAuthPublicClient("cross-origin-browser", (callback,)),),
                oauth_consent_mode="interactive",
            )
        ).as_fastapi()

    mock_origin = f"http://{serve_foundry(create_mock)}"
    _run(chromium_node, "--cross-origin", mock_origin, callback)


@pytest.mark.sdk
def test_chromium_consent_redirects_to_registered_ipv6_callback(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    serve_foundry_ipv6: Callable[[Callable[[str], FastAPI]], str],
    chromium_node: str,
) -> None:
    def create_callback_app(_origin: str) -> FastAPI:
        app = FastAPI()

        @app.get("/callback")
        def receive_callback() -> dict[str, bool]:
            return {"received": True}

        return app

    callback = f"http://{serve_foundry_ipv6(create_callback_app)}/callback"

    def create_mock(_origin: str) -> FastAPI:
        return FoundryMock(
            FoundryMockConfig(
                auth="strict",
                oauth_clients=(OAuthPublicClient("cross-origin-browser", (callback,)),),
                oauth_consent_mode="interactive",
            )
        ).as_fastapi()

    mock_origin = f"http://{serve_foundry(create_mock)}"
    _run(chromium_node, "--cross-origin", mock_origin, callback)


@pytest.mark.sdk
def test_chromium_sign_out_waits_for_scheduled_refresh(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    chromium_node: str,
) -> None:
    elapsed = [0.0]
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed[0])
    bundle = tmp_path / "oauth-example.js"
    _run(chromium_node, "--bundle", str(bundle))
    example = _load_example_module()

    def create_app(origin: str) -> FastAPI:
        return example.create_app(origin, bundle_path=bundle, test_clock=elapsed)

    host = serve_foundry(create_app)
    _run(chromium_node, "--refresh-race", f"http://{host}")


def _run(node: str, *args: str) -> None:
    result = subprocess.run(
        [node, "oauth-flow.mjs", *args],
        cwd=_HARNESS,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

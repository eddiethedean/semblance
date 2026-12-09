"""Run the published TypeScript OSDK OAuth client in Chromium."""

import importlib.util
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI

from semblance_foundry import oauth

_HARNESS = Path(__file__).with_name("typescript")
_EXAMPLE_DIR = Path(__file__).resolve().parents[4] / "examples" / "foundry_browser_oauth"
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


@pytest.mark.sdk
def test_typescript_osdk_interactive_consent_refresh_and_sign_out(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if node is None or not (_HARNESS / "node_modules" / "@osdk" / "oauth").is_dir():
        pytest.skip(
            "Install Node and run npm ci in the TypeScript compatibility directory"
        )

    elapsed = [0.0]
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed[0])
    bundle = tmp_path / "oauth-example.js"
    _run(node, "--bundle", str(bundle))
    example = _load_example_module()

    def create_app(origin: str) -> FastAPI:
        return example.create_app(
            origin,
            bundle_path=bundle,
            test_clock=elapsed,
        )

    host = serve_foundry(create_app)
    _run(node, f"http://{host}")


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

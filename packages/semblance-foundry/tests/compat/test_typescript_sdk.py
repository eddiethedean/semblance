"""Run the published TypeScript OSDK OAuth client in Chromium."""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse

from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthPublicClient

_HARNESS = Path(__file__).with_name("typescript")


@pytest.mark.sdk
def test_typescript_osdk_pkce_refresh_and_sign_out(
    serve_foundry: Callable[[Callable[[str], FastAPI]], str],
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if node is None or not (_HARNESS / "node_modules" / "@osdk" / "oauth").is_dir():
        pytest.skip(
            "Install Node and run npm ci in the TypeScript compatibility directory"
        )

    bundle = tmp_path / "oauth-test.js"
    _run(node, "--bundle", str(bundle))

    def create_app(origin: str) -> FastAPI:
        mock = (
            FoundryMock(
                FoundryMockConfig(
                    auth="strict",
                    oauth_clients=(
                        OAuthPublicClient(
                            "test-osdk-browser",
                            (f"{origin}/callback",),
                            ("api:use-ontologies-read",),
                        ),
                    ),
                )
            )
            .load_bundled_fixture()
            .as_fastapi()
        )
        app = FastAPI()

        @app.get("/app", response_class=HTMLResponse)
        @app.get("/callback", response_class=HTMLResponse)
        def browser_app() -> str:
            return (
                "<!doctype html><title>OAuth compatibility test</title>"
                '<script src="/oauth-test.js"></script>'
            )

        @app.get("/oauth-test.js")
        def browser_bundle() -> FileResponse:
            return FileResponse(bundle, media_type="text/javascript")

        app.mount("/", mock)
        return app

    host = serve_foundry(create_app)
    _run(node, f"http://{host}")


def _run(node: str, *args: str) -> None:
    result = subprocess.run(
        [node, "oauth-flow.mjs", *args],
        cwd=_HARNESS,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

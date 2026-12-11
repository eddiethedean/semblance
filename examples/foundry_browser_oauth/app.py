"""Serve the same-origin Foundry OAuth browser example."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse

from semblance.oauth_http import OAuthLoginConfig
from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthPublicClient

_HERE = Path(__file__).resolve().parent
_CLIENT_ID = "local-osdk-browser"
_SCOPE = "api:use-ontologies-read"
_DEFAULT_ORIGIN = "http://localhost:8000"


def create_app(
    origin: str = _DEFAULT_ORIGIN,
    *,
    bundle_path: Path | None = None,
    test_clock: list[float] | None = None,
    fixture_login: OAuthLoginConfig | None = None,
) -> FastAPI:
    """Build the example server; ``test_clock`` enables a test-only clock hook."""
    client_bundle = bundle_path or _HERE / "dist" / "client.js"
    redirect_uri = f"{origin}/callback"
    foundry = (
        FoundryMock(
            FoundryMockConfig(
                auth="strict",
                oauth_clients=(
                    OAuthPublicClient(_CLIENT_ID, (redirect_uri,), (_SCOPE,)),
                ),
                oauth_access_token_ttl=300,
                oauth_consent_mode="interactive",
                oauth_login=fixture_login,
            )
        )
        .load_bundled_fixture()
        .as_fastapi()
    )
    app = FastAPI(title="Foundry OAuth browser example")

    @app.get("/", response_class=HTMLResponse)
    @app.get("/callback", response_class=HTMLResponse)
    def browser_app() -> str:
        return (_HERE / "index.html").read_text(encoding="utf-8")

    @app.get("/client.js")
    def client_script() -> FileResponse:
        if not client_bundle.is_file():
            raise HTTPException(
                status_code=503,
                detail="Build the browser client with `npm run build` first.",
            )
        return FileResponse(client_bundle, media_type="text/javascript")

    if test_clock is not None:

        @app.post("/__test/advance-clock")
        def advance_clock(
            seconds: int = Query(ge=0, le=31_536_000),
        ) -> dict[str, float]:
            test_clock[0] += seconds
            return {"now": test_clock[0]}

    app.mount("/", foundry)
    return app


app = create_app()

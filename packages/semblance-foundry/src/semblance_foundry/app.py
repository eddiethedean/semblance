"""FoundryMock factory and ASGI construction."""

from __future__ import annotations

import random
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Self

from fastapi import FastAPI

from semblance.security import SecurityRuntime
from semblance.security_adapter import native_verifiers
from semblance_foundry.auth import FoundryMiddleware
from semblance_foundry.compatibility import manifest_json
from semblance_foundry.config import FoundryMockConfig
from semblance_foundry.errors import control_error, register_exception_handlers
from semblance_foundry.fixtures.loaders import (
    apply_fixture,
    bundled_acme_path,
    load_fixture_file,
)
from semblance_foundry.ids import PageTokenCodec, rid_secret
from semblance_foundry.oauth import OAuthTokenIssuer
from semblance_foundry.services.ontologies import create_ontology_router
from semblance_foundry.state import FoundryState, OntologyMutations

_BUNDLED_FIXTURES = {"acme": bundled_acme_path}


def _distribution_version() -> str:
    try:
        return pkg_version("semblance-foundry")
    except PackageNotFoundError:
        return "0.4.0"


class FoundryMock:
    """Fixture-backed local simulation of selected Foundry API v2 operations."""

    def __init__(self, config: FoundryMockConfig | None = None) -> None:
        self.config = config or FoundryMockConfig()
        self.state = FoundryState(seed=self.config.seed)
        self.page_token_codec = PageTokenCodec(rid_secret(self.config.seed))
        self._rng = random.Random(self.config.seed)
        self._oauth = (
            OAuthTokenIssuer(
                self.config.oauth_clients,
                self.config.oauth_access_token_ttl,
                auto_approve=self.config.oauth_auto_approve,
                consent_mode=self.config.oauth_consent_mode,
                login=self.config.oauth_login,
                oidc=self.config.oauth_oidc,
                clock=self.config.oauth_clock,
            )
            if self.config.oauth_clients
            else None
        )
        self.security = (
            SecurityRuntime(self.config.security) if self.config.security else None
        )
        self._security_verifiers = native_verifiers(
            self.config.security, self.config.tokens, self._oauth
        )
        self.ontologies = OntologyMutations(self.state)

    def reset_security(self) -> None:
        """Clear local OAuth grants and restore the fixture security profile."""
        if self.security is not None:
            self.security.reset()
        if self._oauth is not None:
            self._oauth.reset()

    def load_fixture(self, path: str | Path) -> Self:
        doc = load_fixture_file(path)
        staged_state = FoundryState(seed=self.config.seed)
        staged_state.query_callbacks.update(self.state.query_callbacks)
        apply_fixture(doc, staged_state)
        staged_state.revision = max(staged_state.revision, self.state.revision + 1)
        self.state = staged_state
        self.ontologies._state = staged_state
        return self

    def load_bundled_fixture(self, name: str = "acme") -> Self:
        """Load a fixture shipped with the package (currently ``acme``)."""
        loader = _BUNDLED_FIXTURES.get(name)
        if loader is None:
            known = ", ".join(sorted(_BUNDLED_FIXTURES))
            raise ValueError(
                f"unknown bundled fixture {name!r}; expected one of: {known}"
            )
        return self.load_fixture(loader())

    def register_query(self, api_name: str, fn: Callable[..., Any]) -> None:
        """Register an allow-listed Python callback for query execute."""
        self.state.register_query(api_name, fn)

    def as_fastapi(self) -> FastAPI:
        app = FastAPI(
            title="semblance-foundry",
            description=(
                "Unofficial local simulation of selected Palantir Foundry "
                "API v2 ontology operations. Not affiliated with Palantir."
            ),
            version=_distribution_version(),
        )
        app.state.foundry_mock = self
        register_exception_handlers(app, self.config.seed)
        app.state.security_runtime = self.security
        app.state.security_verifiers = self._security_verifiers
        app.state.security_tenant = self.config.security_tenant
        app.add_middleware(
            FoundryMiddleware,
            config=self.config,
            rng=self._rng,
            error_counter={"n": 0},
            oauth=self._oauth,
        )
        app.include_router(create_ontology_router())
        if self._oauth is not None:
            app.include_router(self._oauth.router())

        @app.get("/.well-known/foundry-mock-compatibility.json")
        def compatibility() -> dict[str, Any]:
            return manifest_json()

        if self.security is not None:
            self.security.openapi_security(
                app, applies_to=lambda method, path: path.startswith("/api/")
            )
            if self.security.controls is not None:
                self.security.controls.wrap(app, formatter=control_error)
        return app

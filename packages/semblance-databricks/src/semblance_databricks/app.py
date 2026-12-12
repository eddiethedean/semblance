"""DatabricksMock factory and ASGI construction."""

from __future__ import annotations

import random
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from threading import Lock
from typing import Any, Self

from fastapi import FastAPI

from semblance.security import SecurityRuntime
from semblance.security_adapter import native_verifiers
from semblance_databricks.auth import DatabricksMiddleware
from semblance_databricks.compatibility import manifest_json
from semblance_databricks.config import DatabricksMockConfig
from semblance_databricks.errors import control_error, register_exception_handlers
from semblance_databricks.fixtures.loaders import (
    apply_fixture,
    bundled_acme_path,
    load_fixture_file,
)
from semblance_databricks.ids import PageTokenCodec, token_secret
from semblance_databricks.oauth import DatabricksOAuth
from semblance_databricks.services.clusters import create_clusters_router
from semblance_databricks.services.dbfs import create_dbfs_router
from semblance_databricks.services.dbsql import create_dbsql_router
from semblance_databricks.services.jobs import create_jobs_router
from semblance_databricks.services.permissions import create_permissions_router
from semblance_databricks.services.secrets import create_secrets_router
from semblance_databricks.services.workspace import create_workspace_router
from semblance_databricks.state import DatabricksState

_BUNDLED_FIXTURES = {"acme": bundled_acme_path}


def _distribution_version() -> str:
    try:
        return pkg_version("semblance-databricks")
    except PackageNotFoundError:
        return "0.5.0"


class DatabricksMock:
    """Fixture-backed local simulation of selected Databricks REST operations."""

    def __init__(self, config: DatabricksMockConfig | None = None) -> None:
        self.config = config or DatabricksMockConfig()
        self.state = DatabricksState(seed=self.config.seed)
        self._dbfs_write_lock = Lock()
        self.page_token_codec = PageTokenCodec(token_secret(self.config.seed))
        self._rng = random.Random(self.config.seed)
        self._oauth = (
            DatabricksOAuth(
                self.config.oauth_clients,
                self.config.oauth_access_token_ttl,
                self.config.oauth_refresh_token_ttl,
                self.config.oauth_refresh_token_rotation,
                self.config.oauth_absolute_session_ttl,
                basic_auth_form_encoded=self.config.oauth_basic_auth_form_encoded,
                login=self.config.oauth_login,
                oidc=self.config.oauth_oidc,
                clock=self.config.oauth_clock,
                device=self.config.oauth_device,
                simulator_revocation=self.config.oauth_simulator_revocation,
            )
            if self.config.oauth_clients
            else None
        )
        self.security = (
            SecurityRuntime(self.config.security) if self.config.security else None
        )
        self._security_verifiers = native_verifiers(
            self.config.security, self.config.tokens, self._oauth, scope="all-apis"
        )

    def reset_security(self) -> None:
        """Clear local OAuth grants and restore the fixture security profile."""
        if self.security is not None:
            self.security.reset()
        if self._oauth is not None:
            self._oauth.reset()

    def load_fixture(self, path: str | Path) -> Self:
        doc = load_fixture_file(path)
        staged_state = DatabricksState(seed=self.config.seed)
        staged_state.statement_callbacks.update(self.state.statement_callbacks)
        staged_state.user = dict(self.state.user)
        apply_fixture(doc, staged_state)
        staged_state.revision = max(staged_state.revision, self.state.revision + 1)
        self.state = staged_state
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

    def tick(self) -> None:
        """Advance virtual-clock cluster and run state machines."""
        self.state.tick()

    def register_statement(self, key: str, fn: Callable[..., Any]) -> None:
        """Register an allow-listed callback keyed by SQL text or warehouse id.

        The callback must return a mapping with ``data_array`` for a list of rows,
        or ``chunks`` for a list of such row arrays. Each row is a list of values.
        """
        self.state.statement_callbacks[key] = fn

    def as_fastapi(self) -> FastAPI:
        app = FastAPI(
            title="semblance-databricks",
            description=(
                "Unofficial local simulation of selected Databricks workspace "
                "REST operations. Not affiliated with Databricks."
            ),
            version=_distribution_version(),
        )
        app.state.databricks_mock = self
        register_exception_handlers(app)
        app.state.security_runtime = self.security
        app.state.security_verifiers = self._security_verifiers
        app.state.security_tenant = self.config.security_tenant
        app.add_middleware(
            DatabricksMiddleware,
            config=self.config,
            rng=self._rng,
            oauth=self._oauth,
        )
        app.include_router(create_clusters_router())
        app.include_router(create_jobs_router())
        app.include_router(create_workspace_router())
        app.include_router(create_dbsql_router())
        app.include_router(create_secrets_router())
        app.include_router(create_dbfs_router())
        app.include_router(create_permissions_router())
        if self._oauth is not None:
            app.include_router(self._oauth.router())

        @app.get("/.well-known/semblance-databricks-compat.json")
        def compatibility() -> dict[str, Any]:
            return manifest_json()

        if self.security is not None:
            self.security.openapi_security(
                app, applies_to=lambda method, path: path.startswith("/api/")
            )
            if self.security.controls is not None:
                self.security.controls.wrap(app, formatter=control_error)
        return app

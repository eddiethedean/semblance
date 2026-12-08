"""Local HTTP server for pinned Databricks SDK compatibility tests."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

import pytest
import uvicorn
from fastapi import FastAPI

from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
)


@contextmanager
def _serve_databricks(app: FastAPI) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        hostname = f"{host}:{port}"
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                loop="asyncio",
                ws="none",
                log_level="warning",
            )
        )
        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [listener]},
            daemon=True,
        )
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while (
                not server.started and thread.is_alive() and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert server.started, "Local Databricks mock failed to start"
            yield hostname
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "Local Databricks mock failed to stop"


@pytest.fixture
def serve_databricks() -> Iterator[Callable[[DatabricksMockConfig], str]]:
    with ExitStack() as stack:

        def serve(config: DatabricksMockConfig) -> str:
            mock = DatabricksMock(config).load_bundled_fixture()
            return stack.enter_context(_serve_databricks(mock.as_fastapi()))

        yield serve

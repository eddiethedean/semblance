"""Local HTTP server shared by the optional Foundry SDK tests."""

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

import pytest
import uvicorn
from fastapi import FastAPI


@contextmanager
def _serve_foundry(create_app: Callable[[str], FastAPI]) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        hostname = f"{host}:{port}"
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(f"http://{hostname}"),
                loop="asyncio",
                ws="none",
                log_level="warning",
            )
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while (
                not server.started and thread.is_alive() and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert server.started, "Local Foundry mock failed to start"
            yield hostname
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "Local Foundry mock failed to stop"


@pytest.fixture
def serve_foundry() -> Iterator[Callable[[Callable[[str], FastAPI]], str]]:
    with ExitStack() as stack:
        yield lambda create_app: stack.enter_context(_serve_foundry(create_app))

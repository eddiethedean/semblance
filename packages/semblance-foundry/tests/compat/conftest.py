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
def _serve_foundry(
    create_app: Callable[[str], FastAPI], host: str = "127.0.0.1"
) -> Iterator[str]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
        hostname = f"[{host}]:{port}" if family == socket.AF_INET6 else f"{host}:{port}"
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


@pytest.fixture
def serve_foundry_ipv6() -> Iterator[Callable[[Callable[[str], FastAPI]], str]]:
    with ExitStack() as stack:
        yield lambda create_app: stack.enter_context(
            _serve_foundry(create_app, host="::1")
        )

"""Request parsing limits and content-type checks."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from semblance_databricks import DatabricksMock, DatabricksMockConfig
from semblance_databricks.errors import DatabricksError
from semblance_databricks.http import json_object


def test_mutating_routes_reject_simple_content_types_without_writes() -> None:
    mock = DatabricksMock(DatabricksMockConfig())
    client = TestClient(mock.as_fastapi())
    initial_revision = mock.state.revision

    response = client.post(
        "/api/2.2/jobs/create",
        content=b'{"name":"cross-site"}',
        headers={"Content-Type": "text/plain"},
    )

    assert response.status_code == 415
    assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert mock.state.jobs == {}
    assert mock.state.revision == initial_revision


def test_empty_mutating_request_requires_json_content_type() -> None:
    mock = DatabricksMock(DatabricksMockConfig())
    client = TestClient(mock.as_fastapi())

    response = client.post("/api/2.2/jobs/create")

    assert response.status_code == 415
    assert mock.state.jobs == {}


def test_json_content_type_accepts_charset_and_exact_body_limit() -> None:
    mock = DatabricksMock(DatabricksMockConfig(max_json_body_bytes=2))
    client = TestClient(mock.as_fastapi())

    response = client.post(
        "/api/2.2/jobs/create",
        content=b"{}",
        headers={"Content-Type": "Application/JSON; charset=utf-8"},
    )

    assert response.status_code == 200


def test_json_body_limit_rejects_declared_oversize_before_mutation() -> None:
    mock = DatabricksMock(DatabricksMockConfig(max_json_body_bytes=16))
    client = TestClient(mock.as_fastapi())

    response = client.post("/api/2.2/jobs/create", json={"name": "x" * 32})

    assert response.status_code == 413
    assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert mock.state.jobs == {}


def test_json_body_limit_is_enforced_while_streaming() -> None:
    messages = [
        {"type": "http.request", "body": b'{"a":', "more_body": True},
        {"type": "http.request", "body": b"1}", "more_body": False},
    ]

    async def receive() -> dict[str, object]:
        return messages.pop(0)

    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        },
        receive,
    )

    with pytest.raises(DatabricksError) as exc_info:
        asyncio.run(json_object(request, max_bytes=6))

    assert exc_info.value.status_code == 413


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_json_body_limit_config_must_be_positive_integer(value: object) -> None:
    with pytest.raises(ValueError, match="max_json_body_bytes"):
        DatabricksMockConfig(max_json_body_bytes=value)  # type: ignore[arg-type]

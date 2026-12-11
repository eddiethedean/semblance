"""Response projection contracts for the shared adapter route."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from semblance.security import (
    ResponseProjection,
    SecurityPolicy,
    SecurityProfile,
    SecurityRuntime,
)
from semblance.security_adapter import SecurityRoute


class Record(BaseModel):
    id: str


def _projection_client(
    handler: Callable[..., Any],
    projection: type[BaseModel],
    *,
    project_whole_response: bool = False,
) -> TestClient:
    app = FastAPI()
    app.state.security_runtime = SecurityRuntime(
        SecurityProfile(
            operations={
                "GET /records": SecurityPolicy(
                    requirements=((),),
                    response_projections=(ResponseProjection(projection),),
                    project_whole_response=project_whole_response,
                )
            }
        )
    )
    router = APIRouter(route_class=SecurityRoute)
    router.get("/records")(handler)
    app.include_router(router)
    return TestClient(app)


def _get_projected(payload: Any, projection: type[BaseModel]) -> Any:
    with _projection_client(lambda: payload, projection) as client:
        response = client.get("/records")
    assert response.status_code == 200
    return response.json()


def test_project_adapter_list() -> None:
    payload = [{"id": "alpha", "label": "fixture"}]

    assert _get_projected(payload, Record) == [{"id": "alpha"}]


def test_project_adapter_single_collection_preserves_pagination() -> None:
    payload = {
        "jobs": [{"id": "alpha", "label": "fixture"}],
        "has_more": True,
        "next_page_token": "page-two",
    }

    assert _get_projected(payload, Record) == {
        "jobs": [{"id": "alpha"}],
        "has_more": True,
        "next_page_token": "page-two",
    }


@pytest.mark.parametrize("related_field", ["items", "related"])
def test_project_adapter_envelope_with_multiple_collections(
    related_field: str,
) -> None:
    class RelatedRecord(BaseModel):
        name: str

    class Envelope(BaseModel):
        data: list[Record]
        related: list[RelatedRecord] = Field(alias=related_field)
        next_page_token: str

    payload = {
        "data": [{"id": "alpha", "label": "fixture"}],
        related_field: [{"name": "beta", "label": "fixture"}],
        "next_page_token": "page-two",
        "internal": "fixture",
    }

    assert _get_projected(payload, Envelope) == {
        "data": [{"id": "alpha"}],
        related_field: [{"name": "beta"}],
        "next_page_token": "page-two",
    }


def test_whole_response_projection_with_optional_collection_across_pages() -> None:
    class Envelope(BaseModel):
        data: list[Record]
        related: list[Record] | None = None
        next_page_token: str | None = None

    def records(page: int) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "data": [{"id": "alpha", "label": "fixture"}] if page < 3 else [],
            "internal": "fixture",
        }
        if page == 1:
            payload["related"] = [{"id": "beta", "label": "fixture"}]
        if page < 3:
            payload["next_page_token"] = str(page + 1)
        return payload

    expected_pages = [
        {
            "data": [{"id": "alpha"}],
            "related": [{"id": "beta"}],
            "next_page_token": "2",
        },
        {"data": [{"id": "alpha"}], "related": None, "next_page_token": "3"},
        {"data": [], "related": None, "next_page_token": None},
    ]
    with _projection_client(records, Envelope, project_whole_response=True) as client:
        for page, expected in enumerate(expected_pages, start=1):
            response = client.get("/records", params={"page": page})
            assert response.status_code == 200
            assert response.json() == expected

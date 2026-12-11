"""Response projection contracts for the shared adapter route."""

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


def _get_projected(payload: Any, projection: type[BaseModel]) -> Any:
    app = FastAPI()
    app.state.security_runtime = SecurityRuntime(
        SecurityProfile(
            operations={
                "GET /records": SecurityPolicy(
                    requirements=((),),
                    response_projections=(ResponseProjection(projection),),
                )
            }
        )
    )
    router = APIRouter(route_class=SecurityRoute)

    @router.get("/records")
    def records() -> Any:
        return payload

    app.include_router(router)
    with TestClient(app) as client:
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

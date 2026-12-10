"""Tests for PaginatedResponse and pagination helpers."""

from typing import Annotated

import pytest
from pydantic import BaseModel

from semblance import (
    ErrorCase,
    FromInput,
    PageParams,
    PaginatedResponse,
    ScenarioStep,
    SemblanceAPI,
)
from semblance.factory import ListGenerationLimitError, build_list, build_response
from semblance.testing import test_client as make_client
from tests.example_models import User


class UserListQuery(PageParams, BaseModel):
    name: str = "alice"


def test_paginated_response_offset_zero():
    """offset=0, limit=3: total equals pool size and items length."""
    api = SemblanceAPI(seed=42)
    api.get("/users", input=UserListQuery, output=PaginatedResponse[User])(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/users?name=paged&limit=3&offset=0")
    assert r.status_code == 200
    data = r.json()
    assert data["limit"] == 3
    assert data["offset"] == 0
    assert data["total"] == 3
    assert len(data["items"]) == 3


def test_paginated_response_with_offset():
    """offset=10, limit=5: total is simulated pool size before slicing."""
    api = SemblanceAPI(seed=42)
    api.get("/users", input=UserListQuery, output=PaginatedResponse[User])(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/users?name=paged&limit=5&offset=10")
    assert r.status_code == 200
    data = r.json()
    assert data["limit"] == 5
    assert data["offset"] == 10
    assert data["total"] == 15
    assert len(data["items"]) == 5


def test_pagination_limit_offset_fallback_on_invalid_limit():
    """Pagination uses fallback when limit cannot be coerced to int."""

    class BadLimitQuery(BaseModel):
        limit: str = "not-a-number"
        offset: int = 0
        name: str = "x"

    result = build_response(
        PaginatedResponse[User],
        BadLimitQuery,
        BadLimitQuery(),
        seed=1,
    )
    assert result.limit == 10
    assert result.offset == 0
    assert result.total == 10
    assert len(result.items) == 10


def test_pagination_limit_offset_fallback_on_invalid_offset():
    """Pagination uses fallback when offset cannot be coerced to int."""

    class BadOffsetQuery(BaseModel):
        limit: int = 5
        offset: str = "invalid"
        name: str = "x"

    result = build_response(
        PaginatedResponse[User],
        BadOffsetQuery,
        BadOffsetQuery(),
        seed=1,
    )
    assert result.limit == 5
    assert result.offset == 0
    assert result.total == 5
    assert len(result.items) == 5


def test_paginated_filter_by_short_pool():
    """When filter_by undershoots, total reflects actual pool size."""

    class UserWithRole(BaseModel):
        name: Annotated[str, FromInput("name")]
        role: str

    class QueryWithRole(BaseModel):
        name: str = "x"
        role: str = "rare_role_xyz"
        limit: int = 5
        offset: int = 12

    result = build_response(
        PaginatedResponse[UserWithRole],
        QueryWithRole,
        QueryWithRole(),
        seed=1,
        filter_by="role",
    )
    assert result.total <= 17
    assert len(result.items) <= result.limit
    if result.total > result.offset:
        assert len(result.items) == min(result.limit, result.total - result.offset)
    else:
        assert len(result.items) == 0


def test_build_response_paginated_with_filter_by():
    """Paginated filter_by returns items matching filter field."""

    class UserWithStatus(BaseModel):
        name: Annotated[str, FromInput("name")]
        status: Annotated[str, FromInput("status")]

    class QueryWithStatus(BaseModel):
        name: str = "x"
        status: str = "active"
        limit: int = 5
        offset: int = 0

    query = QueryWithStatus(name="alice", status="active", limit=3, offset=0)
    result = build_response(
        PaginatedResponse[UserWithStatus],
        QueryWithStatus,
        query,
        seed=1,
        filter_by="status",
    )
    assert result.limit == 3
    assert result.offset == 0
    assert result.total == 3
    assert len(result.items) == 3
    for item in result.items:
        assert item.status == "active"


def test_list_generation_budget_rejects_before_building_items(monkeypatch):
    import semblance.factory as factory

    def unexpected_build(*args, **kwargs):
        raise AssertionError("generation must not start over the configured budget")

    monkeypatch.setattr(factory, "_build_with_computed", unexpected_build)
    query = UserListQuery(name="x")

    with pytest.raises(ListGenerationLimitError, match="maximum is 1,000"):
        build_list(
            User,
            UserListQuery,
            query,
            count=1001,
            max_generation_attempts=1000,
        )


def test_filter_by_budget_accounts_for_oversampling():
    query = UserListQuery(name="x")

    with pytest.raises(ListGenerationLimitError, match="up to 1,005"):
        build_list(
            User,
            UserListQuery,
            query,
            count=201,
            filter_by="name",
            max_generation_attempts=1000,
        )


def test_paginated_offset_and_limit_share_generation_budget():
    class SmallPageQuery(PageParams, BaseModel):
        name: str = "x"

    api = SemblanceAPI(max_generation_attempts=5)
    api.get("/users", input=SmallPageQuery, output=PaginatedResponse[User])(
        lambda: None
    )
    client = make_client(api.as_fastapi())

    response = client.get("/users?limit=2&offset=4")

    assert response.status_code == 422
    assert "maximum is 5" in response.json()["detail"]


def test_dynamic_list_count_over_budget_returns_422():
    class QueryWithCount(BaseModel):
        count: int = 1

    api = SemblanceAPI(max_generation_attempts=3)
    api.get(
        "/users",
        input=QueryWithCount,
        output=list[User],
        list_count="count",
    )(lambda: None)
    client = make_client(api.as_fastapi())

    response = client.get("/users?count=4")

    assert response.status_code == 422
    assert "maximum is 3" in response.json()["detail"]


def test_openapi_documents_generation_budget_422_response_shapes():
    api = SemblanceAPI(max_generation_attempts=3)
    api.get("/users", input=UserListQuery, output=PaginatedResponse[User])(lambda: None)

    schema = api.as_fastapi().openapi()
    response = schema["paths"]["/users"]["get"]["responses"]["422"]
    response_schema = response["content"]["application/json"]["schema"]
    if "$ref" in response_schema:
        component_name = response_schema["$ref"].rsplit("/", 1)[-1]
        response_schema = schema["components"]["schemas"][component_name]

    detail_schema = response_schema["properties"]["detail"]
    detail_variants = detail_schema.get("anyOf", [detail_schema])

    assert response["description"] == "List generation limit exceeded"
    assert {variant["type"] for variant in detail_variants} == {"array", "string"}


@pytest.mark.parametrize(
    ("options", "description"),
    [
        (
            {"errors": [ErrorCase(lambda query: True, 422, {"code": "mock_error"})]},
            "Mapped error",
        ),
        (
            {"scenario": [ScenarioStep(422, {"code": "mock_error"})]},
            "Scenario step",
        ),
    ],
)
def test_openapi_preserves_configured_422_on_generated_list(options, description):
    api = SemblanceAPI()
    api.get("/users", input=UserListQuery, output=list[User], **options)(lambda: None)
    app = api.as_fastapi()

    response = make_client(app).get("/users")
    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "mock_error"}}

    schema = app.openapi()
    response_doc = schema["paths"]["/users"]["get"]["responses"]["422"]
    response_schema = response_doc["content"]["application/json"]["schema"]
    component_name = response_schema["$ref"].rsplit("/", 1)[-1]
    component = schema["components"]["schemas"][component_name]

    assert (
        response_doc["description"]
        == f"{description} or list generation limit exceeded"
    )
    assert "detail" in component["required"]
    assert component["properties"]["detail"] == {"title": "Detail"}

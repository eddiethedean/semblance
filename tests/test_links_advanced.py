"""Tests for advanced link types: WhenInput, ComputedFrom, nested models, filter_by."""

from typing import Annotated, Self

from pydantic import BaseModel, field_validator, model_validator

from semblance import ComputedFrom, FromInput, SemblanceAPI, WhenInput
from semblance.resolver import resolve_overrides
from semblance.testing import test_client as make_client


def test_when_input_condition_met_applies_link():
    class UserWithStatus(BaseModel):
        name: Annotated[str, FromInput("name")]
        status: Annotated[str, WhenInput("include_status", True, FromInput("status"))]

    class QueryWithStatus(BaseModel):
        name: str = "alice"
        status: str = "active"
        include_status: bool = False

    api = SemblanceAPI()
    api.get("/user", input=QueryWithStatus, output=UserWithStatus)(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/user?name=x&status=admin&include_status=true")
    assert r.status_code == 200
    data = r.json()
    assert data["name"] == "x"
    assert data["status"] == "admin"


def test_when_input_condition_not_met_uses_generated():
    class UserWithStatus(BaseModel):
        status: Annotated[str, WhenInput("include_status", True, FromInput("status"))]

    class QueryWithStatus(BaseModel):
        status: str = "active"
        include_status: bool = False

    overrides = resolve_overrides(UserWithStatus, QueryWithStatus, QueryWithStatus())
    assert "status" not in overrides


def test_nested_model_linking():
    class Address(BaseModel):
        city: Annotated[str, FromInput("city")]

    class UserWithAddress(BaseModel):
        name: Annotated[str, FromInput("name")]
        address: Address

    class QueryWithCity(BaseModel):
        name: str = "alice"
        city: str = "NYC"

    api = SemblanceAPI()
    api.get("/user", input=QueryWithCity, output=UserWithAddress)(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/user?name=foo&city=Boston")
    assert r.status_code == 200
    data = r.json()
    assert data["name"] == "foo"
    assert data["address"]["city"] == "Boston"


def test_computed_from():
    class UserWithFullName(BaseModel):
        first: Annotated[str, FromInput("first")]
        last: Annotated[str, FromInput("last")]
        full: Annotated[str, ComputedFrom(("first", "last"), lambda a, b: f"{a} {b}")]

    class QueryWithNames(BaseModel):
        first: str = "John"
        last: str = "Doe"

    api = SemblanceAPI()
    api.get("/user", input=QueryWithNames, output=UserWithFullName)(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/user?first=Jane&last=Smith")
    assert r.status_code == 200
    data = r.json()
    assert data["first"] == "Jane"
    assert data["last"] == "Smith"
    assert data["full"] == "Jane Smith"


def test_nested_computed_from_uses_generated_sibling():
    class Empty(BaseModel):
        pass

    class Inner(BaseModel):
        value: int = 3
        doubled: Annotated[int, ComputedFrom(("value",), lambda value: value * 2)]

    class Outer(BaseModel):
        inner: Inner

    api = SemblanceAPI(seed=42)
    api.get("/nested", input=Empty, output=Outer)(lambda: None)

    response = make_client(api.as_fastapi()).get("/nested")

    assert response.status_code == 200
    inner = response.json()["inner"]
    assert inner["doubled"] == inner["value"] * 2


def test_computed_from_uses_validated_siblings():
    class Query(BaseModel):
        label: str

    class Item(BaseModel):
        label: Annotated[str, FromInput("label")]
        display: Annotated[str, ComputedFrom(("label",), lambda label: f"Item {label}")]
        summary: Annotated[
            str, ComputedFrom(("display",), lambda display: f"[{display}]")
        ]

        @field_validator("label")
        @classmethod
        def normalize_label(cls, value: str) -> str:
            return value.upper() + "!"

        @field_validator("display")
        @classmethod
        def normalize_display(cls, value: str) -> str:
            return value.upper()

        @model_validator(mode="after")
        def check_summary(self) -> Self:
            if self.summary != f"[{self.display}]":
                raise ValueError("summary must wrap the display")
            return self

    class Group(BaseModel):
        item: Item

    api = SemblanceAPI(seed=42)
    api.get("/item", input=Query, output=Item)(lambda: None)
    api.get("/group", input=Query, output=Group)(lambda: None)
    client = make_client(api.as_fastapi())
    expected = {"label": "BLUE!", "display": "ITEM BLUE!", "summary": "[ITEM BLUE!]"}

    item = client.get("/item?label=blue")
    group = client.get("/group?label=blue")

    assert item.status_code == group.status_code == 200
    assert item.json() == expected
    assert group.json() == {"item": expected}


def test_computed_from_isolates_mutating_model_validators():
    class Query(BaseModel):
        label: str

    class Item(BaseModel):
        label: Annotated[str, FromInput("label")]
        display: Annotated[str, ComputedFrom(("label",), lambda label: f"Item {label}")]

        @model_validator(mode="before")
        @classmethod
        def normalize_label(cls, data: dict[str, str]) -> dict[str, str]:
            data["label"] += "!"
            return data

    api = SemblanceAPI(seed=42)
    api.get("/item", input=Query, output=Item)(lambda: None)
    response = make_client(api.as_fastapi()).get("/item?label=blue")

    assert response.status_code == 200
    assert response.json() == {"label": "blue!", "display": "Item blue!"}


def test_filter_by_filters_generated_field():
    """filter_by must constrain a generated field, not a FromInput-bound one."""
    from typing import Literal

    class Query(BaseModel):
        name: str = "alice"
        role: str = "admin"

    class User(BaseModel):
        name: Annotated[str, FromInput("name")]
        role: Literal["admin", "guest"]

    api = SemblanceAPI(seed=42)
    api.get(
        "/users",
        input=Query,
        output=list[User],
        list_count=5,
        filter_by="role",
    )(lambda: None)
    client = make_client(api.as_fastapi())
    r = client.get("/users?name=x&role=admin")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 5
    assert all(item["role"] == "admin" for item in data)

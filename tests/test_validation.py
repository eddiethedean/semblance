"""Tests for link validation at as_fastapi() and validate_specs()."""

from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from semblance import (
    ComputedFrom,
    DateRangeFrom,
    FromInput,
    FromJsonFixture,
    PageSlice,
    SemblanceAPI,
    WhenInput,
)
from semblance.validation import get_duplicate_endpoint_errors, validate_specs


def test_validate_specs_valid_from_input():
    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromInput("name")]

    api = SemblanceAPI()
    api.get("/users", input=Query, output=Out)(lambda: None)
    assert validate_specs(api.get_endpoint_specs()) == []


def test_validate_specs_invalid_from_input_missing_field():
    class Query(BaseModel):
        name: str = "x"

    class OutWithLink(BaseModel):
        name: Annotated[str, FromInput("typo")]

    api = SemblanceAPI()
    api.get("/users", input=Query, output=OutWithLink)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "typo" in errors[0]
    assert "GET" in errors[0]
    assert "/users" in errors[0]


def test_as_fastapi_raises_on_invalid_from_input():
    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromInput("wrong_field")]

    api = SemblanceAPI(validate_links=True)
    api.get("/users", input=Query, output=Out)(lambda: None)
    with pytest.raises(ValueError) as exc_info:
        api.as_fastapi()
    msg = str(exc_info.value)
    assert "Link validation failed" in msg
    assert "wrong_field" in msg
    assert "/users" in msg


def test_validate_specs_checks_every_branch_of_a_list_and_model_union():
    class Query(BaseModel):
        name: str

    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]

    class Summary(BaseModel):
        title: Annotated[str, FromInput("name")]

    class Alternate(BaseModel):
        detail: Annotated[str, FromInput("missing")]

    class Output(BaseModel):
        value: list[Item] | Summary | Alternate

    api = SemblanceAPI()
    api.get("/group", input=Query, output=Output)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "value.detail" in errors[0]
    assert "missing" in errors[0]


def test_validate_specs_valid_computed_from():
    class Query(BaseModel):
        first: str = "a"
        last: str = "b"

    class Out(BaseModel):
        first: Annotated[str, FromInput("first")]
        last: Annotated[str, FromInput("last")]
        full: Annotated[str, ComputedFrom(("first", "last"), lambda a, b: f"{a} {b}")]

    api = SemblanceAPI()
    api.get("/user", input=Query, output=Out)(lambda: None)
    assert validate_specs(api.get_endpoint_specs()) == []


def test_validate_specs_invalid_computed_from_missing_dependency():
    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromInput("name")]
        full: Annotated[str, ComputedFrom(("nonexistent",), lambda x: x)]

    api = SemblanceAPI()
    api.get("/user", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "nonexistent" in errors[0]
    assert "ComputedFrom" in errors[0]


def test_validate_specs_invalid_date_range_from():
    from datetime import datetime

    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromInput("name")]
        created_at: Annotated[datetime, DateRangeFrom("missing_start", "missing_end")]

    api = SemblanceAPI()
    api.get("/users", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 2
    assert any("missing_start" in e for e in errors)
    assert any("missing_end" in e for e in errors)


def test_validate_specs_invalid_when_input():
    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        status: Annotated[str, WhenInput("missing_flag", True, FromInput("status"))]

    api = SemblanceAPI()
    api.get("/user", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) >= 1
    assert any("missing_flag" in e for e in errors)


def test_validate_specs_nested_model_invalid_link():
    class Query(BaseModel):
        city: str = "NYC"

    class Address(BaseModel):
        city: Annotated[str, FromInput("typo_city")]

    class Out(BaseModel):
        address: Address

    api = SemblanceAPI()
    api.get("/user", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "address." in errors[0] or "address" in errors[0]
    assert "typo_city" in errors[0]


def test_as_fastapi_validates_self_referential_list() -> None:
    class Query(BaseModel):
        pass

    class Node(BaseModel):
        name: str
        children: list["Node"] = Field(default_factory=list)

    api = SemblanceAPI(validate_links=True)
    api.get("/tree", input=Query, output=Node)(lambda: None)
    app = api.as_fastapi()
    assert "/tree" in app.openapi()["paths"]


def test_validate_specs_reports_recursive_links_on_each_path() -> None:
    class Query(BaseModel):
        pass

    class Branch(BaseModel):
        leaves: list["Leaf"] = Field(default_factory=list)

    class Leaf(BaseModel):
        branch: Branch | None = None
        name: Annotated[str, FromInput("missing")]

    Branch.model_rebuild()

    class Tree(BaseModel):
        left: Branch
        right: Branch

    api = SemblanceAPI()
    api.get("/tree", input=Query, output=Tree)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())

    assert len(errors) == 2
    for error, side in zip(errors, ("left", "right"), strict=True):
        assert f"GET /tree: output field '{side}.leaves[].name'" in error
        assert "has no field 'missing'" in error


def test_validate_links_on_all_variants_of_a_nullable_list():
    class Query(BaseModel):
        name: str

    class First(BaseModel):
        name: Annotated[str, FromInput("name")]

    class Second(BaseModel):
        name: Annotated[str, FromInput("missing")]

    class Output(BaseModel):
        items: list[First | Second] | None = None

    api = SemblanceAPI()
    api.get("/items", input=Query, output=Output)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "items[].name" in errors[0]
    assert "FromInput('missing')" in errors[0]


def test_get_duplicate_endpoint_errors():
    class Query(BaseModel):
        name: str = "x"

    class Out(BaseModel):
        name: str

    api = SemblanceAPI()
    api.get("/dup", input=Query, output=Out)(lambda: None)
    api.get("/dup", input=Query, output=Out)(lambda: None)
    errors = get_duplicate_endpoint_errors(api.get_endpoint_specs())
    assert len(errors) == 1
    assert "Duplicate GET" in errors[0]
    assert "/dup" in errors[0]


def test_validate_specs_missing_fixture_file():
    class Query(BaseModel):
        q: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromJsonFixture("/no/such/fixture.json")]

    api = SemblanceAPI()
    api.get("/f", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert any("does not exist" in e for e in errors)


def test_validate_specs_variant_from_missing_field():
    class Query(BaseModel):
        q: str = "x"

    class Out(BaseModel):
        name: Annotated[str, FromJsonFixture("x.json", variant_from="pageToken")]

    api = SemblanceAPI()
    api.get("/f", input=Query, output=Out)(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert any("pageToken" in e for e in errors)


def test_validate_specs_fixture_inside_page_slice():
    class Query(BaseModel):
        q: str = "x"

    class Row(BaseModel):
        name: Annotated[str, FromJsonFixture("/no/such/fixture.json")]

    api = SemblanceAPI()
    api.get("/f", input=Query, output=PageSlice[Row])(lambda: None)
    errors = validate_specs(api.get_endpoint_specs())
    assert any("does not exist" in e for e in errors)

"""Tests for semblance.factory - build_response, seed determinism, filter_by."""

from copy import copy
from datetime import date
from typing import Annotated, Literal
from unittest.mock import patch

import pytest
from polyfactory.factories.pydantic_factory import ModelFactory
from pydantic import BaseModel, Field, field_validator, model_validator

from semblance import ComputedFrom, FromInput, SemblanceAPI
from semblance.factory import (
    _build_with_computed,
    build_list,
    build_one,
    build_response,
)
from semblance.links import FromHeader
from semblance.testing import test_client as make_client
from tests.example_models import User, UserQuery


def test_build_one_with_seed_produces_deterministic_result():
    query = UserQuery(name="deterministic")
    r1 = build_one(User, UserQuery, query, seed=42)
    r2 = build_one(User, UserQuery, query, seed=42)
    assert r1.name == r2.name == "deterministic"
    assert r1.created_at == r2.created_at


def test_build_list_with_seed_produces_deterministic_results():
    query = UserQuery(name="list_seed")
    r1 = build_list(User, UserQuery, query, count=2, seed=99)
    r2 = build_list(User, UserQuery, query, count=2, seed=99)
    assert [u.name for u in r1] == [u.name for u in r2]
    assert [u.created_at for u in r1] == [u.created_at for u in r2]


def test_build_response_single_with_seed():
    query = UserQuery(name="single_seed")
    r1 = build_response(User, UserQuery, query, seed=123)
    r2 = build_response(User, UserQuery, query, seed=123)
    assert r1.name == r2.name == "single_seed"
    assert r1.created_at == r2.created_at


def test_build_response_invalid_single_model_raises():
    query = UserQuery(name="x")
    with pytest.raises(TypeError, match="Invalid output type"):
        build_response(int, UserQuery, query)


def test_build_response_list_output():
    query = UserQuery(name="list_test")
    result = build_response(list[User], UserQuery, query, list_count=3, seed=1)
    assert isinstance(result, list)
    assert len(result) == 3
    for item in result:
        assert item.name == "list_test"


def test_evaluate_overrides_callable_path():
    query = UserQuery(
        name="callable_test", start_date=date(2024, 1, 1), end_date=date(2024, 12, 31)
    )
    result = build_one(User, UserQuery, query)
    assert result.name == "callable_test"
    assert result.created_at is not None


def test_build_list_with_filter_by_on_generated_field():
    class UserWithRole(BaseModel):
        name: Annotated[str, FromInput("name")]
        role: Literal["admin", "guest"]

    class QueryWithRole(BaseModel):
        name: str = "alice"
        role: str = "admin"

    query = QueryWithRole(name="alice", role="admin")
    result = build_list(
        UserWithRole, QueryWithRole, query, count=5, filter_by="role", seed=42
    )
    assert len(result) == 5
    for item in result:
        assert item.role == "admin"


def test_seeded_list_advances_candidates_and_repeats_the_sequence() -> None:
    class Query(BaseModel):
        role: str

    class Item(BaseModel):
        role: Literal["admin", "guest"]
        id: int

    seed = 42
    initial_query = Query(role="guest")
    first = build_one(Item, Query, initial_query, seed=seed)
    assert isinstance(first, Item)
    query = Query(role="guest" if first.role == "admin" else "admin")

    candidates = build_list(Item, Query, query, count=25, seed=seed)
    assert candidates[0] == first
    assert len({item.model_dump_json() for item in candidates}) > 1
    assert build_list(Item, Query, query, count=25, seed=seed) == candidates

    expected = [item for item in candidates if item.role == query.role][:5]
    assert expected
    for _ in range(2):
        assert (
            build_list(Item, Query, query, count=5, seed=seed, filter_by="role")
            == expected
        )


def test_seeded_filter_stops_at_attempt_budget_when_no_candidate_matches() -> None:
    class Query(BaseModel):
        role: str = "unknown"

    class Item(BaseModel):
        role: Literal["admin", "guest"]

    with patch(
        "semblance.factory._build_with_computed", wraps=_build_with_computed
    ) as build:
        assert (
            build_list(Item, Query, Query(), count=2, seed=42, filter_by="role") == []
        )

    assert build.call_count == 10
    assert len({call.args[2] for call in build.call_args_list}) == 10


def test_nested_list_of_models_builds():
    class Addr(BaseModel):
        city: str = "x"

    class WithAddrs(BaseModel):
        name: Annotated[str, FromInput("name")]
        addresses: list[Addr] = []

    query = UserQuery(name="nested-list")
    result = build_one(WithAddrs, UserQuery, query, seed=42)
    assert result.name == "nested-list"
    assert isinstance(result.addresses, list)


def test_nested_list_items_resolve_links_for_each_request():
    class Query(BaseModel):
        name: str

    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]
        sample: int

    class Output(BaseModel):
        items: list[Item] = Field(min_length=2, max_length=2)

    api = SemblanceAPI(seed=42, validate_links=True)
    api.get("/group", input=Query, output=Output)(lambda: None)

    with make_client(api.as_fastapi()) as client:
        for name in ("Blue", "Green"):
            response = client.get("/group", params={"name": name})
            assert response.status_code == 200
            items = response.json()["items"]
            assert [item["label"] for item in items] == [name, name]
            assert len({item["sample"] for item in items}) == 2
            assert client.get("/group", params={"name": name}).json() == response.json()


def test_nested_list_items_use_request_context_and_computed_siblings():
    class Query(BaseModel):
        name: str

    class Item(BaseModel):
        name: Annotated[str, FromInput("name")] = Field(alias="label")
        region: Annotated[str, FromHeader("x-region")]
        display: Annotated[str, ComputedFrom(("name", "region"), "{} in {}".format)] = (
            Field(alias="description")
        )

    class Output(BaseModel):
        items: list[Item] = Field(alias="results")

    api = SemblanceAPI(seed=42, validate_links=True)
    api.get("/group", input=Query, output=Output)(lambda: None)

    response = make_client(api.as_fastapi()).get(
        "/group", params={"name": "Blue"}, headers={"X-Region": "West"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "results": [{"label": "Blue", "region": "West", "description": "Blue in West"}]
    }


def test_seeded_sibling_lists_use_distinct_random_streams():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]
        serial: int

    class Output(BaseModel):
        first: list[Item] = Field(min_length=2, max_length=2)
        second: list[Item] = Field(min_length=2, max_length=2)

        @model_validator(mode="after")
        def check_disjoint(self):
            assert {item.serial for item in self.first}.isdisjoint(
                item.serial for item in self.second
            )
            return self

    query = UserQuery(name="Blue")
    result = build_one(Output, UserQuery, query, seed=42)
    assert result == build_one(Output, UserQuery, query, seed=42)
    assert [item.label for item in result.first + result.second] == ["Blue"] * 4


def test_nullable_nested_list_keeps_none_and_resolves_present_items():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]

    class Output(BaseModel):
        items: list[Item] | None = None

    query = UserQuery(name="Blue")
    samples = [
        build_one(Output, UserQuery, query, seed=seed).items for seed in range(10)
    ]
    assert any(items is None for items in samples)
    assert any(items for items in samples)
    assert all(item.label == "Blue" for items in samples if items for item in items)


def test_nested_list_resolves_links_in_all_union_variants():
    class First(BaseModel):
        label: Annotated[str, FromInput("name")]
        first: int

    class Second(BaseModel):
        label: Annotated[str, FromInput("name")]
        second: int

    class Output(BaseModel):
        items: list[First | Second] = Field(min_length=12, max_length=12)

    result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
    assert {type(item) for item in result.items} == {First, Second}
    assert [item.label for item in result.items] == ["Blue"] * 12


def test_mixed_list_and_model_union_preserves_links_in_both_branches():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]

    class Summary(BaseModel):
        title: Annotated[str, FromInput("name")]

    class Output(BaseModel):
        value: list[Item] | Summary

    api = SemblanceAPI(seed=2, validate_links=True)
    api.get("/group", input=UserQuery, output=Output)(lambda: None)
    response = make_client(api.as_fastapi()).get("/group", params={"name": "Blue"})
    assert response.status_code == 200
    assert response.json() in (
        {"value": {"title": "Blue"}},
        {"value": [{"label": "Blue"}]},
    )

    query = UserQuery(name="Blue")
    found = set()
    for seed in range(20):
        result = build_one(Output, UserQuery, query, seed=seed)
        found.add(type(result.value))
        if isinstance(result.value, list):
            assert result.value == [Item(label="Blue")]
        else:
            assert result.value == Summary(title="Blue")
    assert found == {list, Summary}


@pytest.mark.parametrize("nullable", [False, True])
def test_mixed_union_with_links_only_on_the_standalone_model(nullable):
    class Item(BaseModel):
        value: int

    class Summary(BaseModel):
        title: Annotated[str, FromInput("name")]

    annotation = list[Item] | Summary
    if nullable:
        annotation |= None

    class Output(BaseModel):
        value: annotation

    found = set()
    for seed in range(40):
        response = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=seed)
        found.add(type(response.value))
        if isinstance(response.value, Summary):
            assert response.value.title == "Blue"
    assert found == ({list, Summary, type(None)} if nullable else {list, Summary})


def test_nested_list_link_values_are_isolated_from_mutating_validators():
    class Query(BaseModel):
        tags: list[str]

    class Item(BaseModel):
        tags: Annotated[list[str], FromInput("tags")]

        @field_validator("tags", mode="before")
        @classmethod
        def append_tag(cls, tags):
            tags.append("x")
            return tags

    class Output(BaseModel):
        items: list[Item] = Field(min_length=2, max_length=2)

    query = Query(tags=["one"])
    result = build_one(Output, Query, query, seed=42)
    assert result.model_dump() == {"items": [{"tags": ["one", "x"]}] * 2}
    assert query.tags == ["one"]


def test_nested_list_applies_links_with_a_registered_model_factory():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]
        serial: int

    with patch.dict(ModelFactory._factory_type_mapping):

        class DefaultFactory(ModelFactory[Item]):
            __model__ = Item
            __set_as_default_factory_for_type__ = True

            label = "default label"
            serial = 123

        class Output(BaseModel):
            items: list[Item] = Field(min_length=2, max_length=2)

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.items == [Item(label="Blue", serial=123)] * 2
        assert ModelFactory._factory_type_mapping[Item] is DefaultFactory


def test_nested_list_matches_reordered_factory_fields_by_name_and_alias():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")] = Field(alias="displayLabel")
        sequence: int

    class Output(BaseModel):
        items: list[Item]

    with patch.dict(ModelFactory._factory_type_mapping):

        class ReversedFactory(ModelFactory[Item]):
            __model__ = Item
            __set_as_default_factory_for_type__ = True
            sequence = 123

            @classmethod
            def get_model_fields(cls):
                return list(reversed(super().get_model_fields()))

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.model_dump(by_alias=True) == {
            "items": [{"displayLabel": "Blue", "sequence": 123}]
        }


def test_nested_list_uses_registered_factory_validation_alias():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")] = Field(validation_alias="wireName")

    class Output(BaseModel):
        items: list[Item]

    with patch.dict(ModelFactory._factory_type_mapping):

        class AliasedFactory(ModelFactory[Item]):
            __model__ = Item
            __set_as_default_factory_for_type__ = True

            @classmethod
            def get_model_fields(cls):
                field = copy(super().get_model_fields()[0])
                field.name = "wireName"
                return [field]

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.model_dump() == {"items": [{"label": "Blue"}]}


def test_linked_nested_lists_keep_registered_parent_factory_collection_settings():
    class Leaf(BaseModel):
        label: Annotated[str, FromInput("name")]

    class Group(BaseModel):
        leaves: list[Leaf]

    class Output(BaseModel):
        groups: list[Group]

    with patch.dict(ModelFactory._factory_type_mapping):

        class GroupFactory(ModelFactory[Group]):
            __model__ = Group
            __set_as_default_factory_for_type__ = True
            __randomize_collection_length__ = True
            __min_collection_length__ = 3
            __max_collection_length__ = 3

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.model_dump() == {"groups": [{"leaves": [{"label": "Blue"}] * 3}]}


def test_nested_list_computes_fields_using_values_from_custom_build():
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]
        serial: int
        summary: Annotated[
            str, ComputedFrom(("label", "serial"), lambda a, b: f"{a} #{b}")
        ] = Field(alias="display")

        @model_validator(mode="after")
        def check_summary(self):
            if self.summary != f"{self.label} #{self.serial}":
                raise ValueError("summary must match the label and serial")
            return self

    class Output(BaseModel):
        items: list[Item] = Field(min_length=2, max_length=2)

    with patch.dict(ModelFactory._factory_type_mapping):

        class CustomFactory(ModelFactory[Item]):
            __model__ = Item
            __set_as_default_factory_for_type__ = True

            @classmethod
            def build(cls, **kwargs):
                return super().build(serial=123, **kwargs)

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.model_dump(by_alias=True) == {
            "items": [{"label": "Blue", "serial": 123, "display": "Blue #123"}] * 2
        }


@pytest.mark.parametrize("direct_build", [False, True])
def test_nested_list_computes_links_from_final_custom_factory_output(direct_build):
    class Item(BaseModel):
        label: Annotated[str, FromInput("name")]
        serial: int
        summary: Annotated[
            str, ComputedFrom(("label", "serial"), lambda a, b: f"{a} #{b}")
        ] = Field(alias="display")
        display_length: Annotated[int, ComputedFrom(("summary",), len)]

        @field_validator("label")
        @classmethod
        def normalize_label(cls, label):
            return label + "!"

        @field_validator("summary")
        @classmethod
        def normalize_summary(cls, summary):
            return f"[{summary}]"

    class Output(BaseModel):
        items: list[Item]

    with patch.dict(ModelFactory._factory_type_mapping):

        class CustomFactory(ModelFactory[Item]):
            __model__ = Item
            __set_as_default_factory_for_type__ = True

            @classmethod
            def build(cls, **kwargs):
                if direct_build:
                    return Item(
                        label=kwargs["label"],
                        serial=123,
                        display="placeholder",
                        display_length=0,
                    )
                item = super().build(**kwargs)
                return item.model_copy(update={"serial": 123})

        result = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
        assert result.model_dump(by_alias=True) == {
            "items": [
                {
                    "label": "Blue!",
                    "serial": 123,
                    "display": "[Blue! #123]",
                    "display_length": 12,
                }
            ]
        }


def test_empty_nested_list_skips_item_resolution(tmp_path):
    from semblance.links import FromJsonFixture

    source = tmp_path / "fixture.json"

    class Item(BaseModel):
        name: Annotated[str, FromJsonFixture(str(source), "/name", strict=True)]

    class Output(BaseModel):
        items: list[Item] = Field(max_length=0)

    assert build_one(Output, UserQuery, UserQuery(name="blue")).model_dump() == {
        "items": []
    }


def test_recursive_nested_list_still_uses_factory_cycle_breaking():
    class Item(BaseModel):
        name: Annotated[str, FromInput("name")]
        children: list["Item"]

    class Output(BaseModel):
        items: list[Item]

    model = build_one(Output, UserQuery, UserQuery(name="Blue"), seed=42)
    assert model.model_dump() == {"items": [{"name": "Blue", "children": []}]}


def test_linked_nonempty_list_breaks_optional_parent_cycle():
    class Child(BaseModel):
        label: Annotated[str, FromInput("name")]
        parent: "Parent | None" = None

    class Parent(BaseModel):
        children: list[Child] = Field(min_length=1, max_length=1)

    Child.model_rebuild()
    api = SemblanceAPI(seed=42, validate_links=True)
    api.post("/group", input=UserQuery, output=Parent)(lambda: None)

    with make_client(api.as_fastapi(), raise_server_exceptions=False) as client:
        response = client.post("/group", json={"name": "Blue"})
    assert response.status_code == 200
    assert response.json() == {"children": [{"label": "Blue", "parent": None}]}


def test_linked_list_keeps_ancestors_across_nested_models():
    class Leaf(BaseModel):
        label: Annotated[str, FromInput("name")]
        root: "Root | None" = None

    class Branch(BaseModel):
        leaf: Leaf

    class Root(BaseModel):
        branches: list[Branch] = Field(min_length=1, max_length=1)

    Leaf.model_rebuild()
    Branch.model_rebuild()
    result = build_one(Root, UserQuery, UserQuery(name="Blue"), seed=42)
    assert result.model_dump() == {
        "branches": [{"leaf": {"label": "Blue", "root": None}}]
    }


def test_computed_from_generated_sibling():
    class Out(BaseModel):
        name: Annotated[str, FromInput("name")]
        suffix: str
        label: Annotated[str, ComputedFrom(("name", "suffix"), lambda a, b: f"{a}-{b}")]

    query = UserQuery(name="ann")
    result = build_one(Out, UserQuery, query, seed=7)
    assert result.label == f"{result.name}-{result.suffix}"

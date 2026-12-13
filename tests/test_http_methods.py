"""Tests for PUT, PATCH, DELETE, rate limiting, and response validation."""

import time
from dataclasses import dataclass, field
from itertools import count
from typing import Annotated, Self
from unittest.mock import patch

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    Json,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from semblance import ErrorCase, FromInput, SemblanceAPI
from semblance.testing import test_client as make_client
from tests.example_models import User, UserQuery


class UpdateBody(BaseModel):
    name: str = "updated"


class DeletePathInput(BaseModel):
    id: str = ""


class PositiveIdPath(BaseModel):
    id: int = 1

    @field_validator("id")
    @classmethod
    def require_positive_id(cls, value: int) -> int:
        if value < 0:
            raise ValueError("must be positive")
        return value


class TestPutPatchDelete:
    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_path_merge_preserves_aliased_body_fields(self, method):
        class Details(BaseModel):
            note: str = Field(alias="wireNote")

        class ItemInput(BaseModel):
            model_config = ConfigDict(extra="forbid")

            id: int = Field(default=0, alias="bodyId")
            label: str = Field(alias="id", serialization_alias="outputLabel")
            category: str = Field(validation_alias=AliasPath("properties", "category"))
            details: Details
            untouched: bool = False

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            label: Annotated[str, FromInput("label")]
            category: Annotated[str, FromInput("category")]

        def check_input(merged):
            assert isinstance(merged.details, Details)
            assert merged.details.note == "fragile"
            assert merged.model_fields_set == {"id", "label", "category", "details"}
            return False

        api = SemblanceAPI()
        api.post("/items", input=ItemInput, output=ItemOutput)(lambda: None)
        getattr(api, method)(
            "/items/{id}",
            input=ItemInput,
            output=ItemOutput,
            errors=[ErrorCase(check_input, 400)],
        )(lambda: None)
        client = make_client(api.as_fastapi())
        body = {
            "id": "sale",
            "properties": {"category": "orders"},
            "details": {"wireNote": "fragile"},
        }

        collection = client.post("/items", json=body)
        assert collection.status_code == 200
        assert collection.json() == {"id": 0, "label": "sale", "category": "orders"}

        for item_body in (body, {**body, "bodyId": 17}):
            item = client.request(method.upper(), "/items/23", json=item_body)
            assert item.status_code == 200
            assert item.json() == {"id": 23, "label": "sale", "category": "orders"}

    def test_path_merge_passes_dicts_to_nested_input_normalizers(self):
        class Details(BaseModel):
            note: str

        class ItemInput(BaseModel):
            id: int = 0
            details: Details

            @model_validator(mode="before")
            @classmethod
            def normalize_details(cls, data):
                note = data["details"].get("note", "")
                return {**data, "details": {"note": note.strip()}}

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[dict[str, str], FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={"details": {"note": " fragile "}})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": {"note": "fragile"}}

    def test_path_merge_accepts_aliases_written_by_input_normalizers(self):
        class ItemInput(BaseModel):
            model_config = ConfigDict(populate_by_name=True)

            id: int = 0
            label: str = Field(alias="displayLabel")

            @model_validator(mode="before")
            @classmethod
            def normalize_label(cls, data):
                if "label" in data:
                    data = dict(data)
                    data["displayLabel"] = data.pop("label")
                return data

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            label: Annotated[str, FromInput("label")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={"label": "sale"})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "label": "sale"}

    def test_path_merge_round_trips_aliased_json_fields(self):
        class ItemInput(BaseModel):
            id: int = 0
            values: Json[list[int]] = Field(alias="payload")

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            values: Annotated[list[int], FromInput("values")]

        api = SemblanceAPI()
        api.post("/items", input=ItemInput, output=ItemOutput)(lambda: None)
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())
        body = {"payload": "[1, 2]"}

        collection = client.post("/items", json=body)
        item = client.post("/items/23", json=body)

        assert collection.status_code == item.status_code == 200
        assert collection.json() == {"id": 0, "values": [1, 2]}
        assert item.json() == {"id": 23, "values": [1, 2]}

    @pytest.mark.parametrize("scalar_serializer", [False, True])
    def test_path_merge_preserves_input_hidden_by_serializers(self, scalar_serializer):
        class ItemInput(BaseModel):
            id: int = 0
            amount: int
            note: str = Field(alias="privateNote", exclude=True)

            @model_serializer(mode="wrap")
            def serialize(self, handler):
                if scalar_serializer:
                    return "<redacted>"
                return {**handler(self), "amount": 0}

        def check_input(merged):
            assert merged.id == 23
            assert merged.amount == 25
            assert merged.note == "internal"
            return False

        api = SemblanceAPI()
        api.delete(
            "/items/{id}", input=ItemInput, errors=[ErrorCase(check_input, 400)]
        )(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.request(
            "DELETE", "/items/23", json={"amount": 25, "privateNote": "internal"}
        )

        assert response.status_code == 204

    def test_path_merge_preserves_nested_aliases_that_overlap_field_names(self):
        class Details(BaseModel):
            label: str = Field(alias="number")
            number: int = Field(alias="wireNumber")

        class ItemInput(BaseModel):
            id: int = 0
            detail: Details

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            detail: Annotated[dict[str, str | int], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post(
            "/items/23", json={"detail": {"number": "Blue", "wireNumber": 7}}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23, "detail": {"label": "Blue", "number": 7}}

    def test_path_merge_overrides_the_supplied_validation_alias(self):
        class ItemInput(BaseModel):
            id: int = Field(
                default=0,
                validation_alias=AliasChoices(AliasPath("items", -1, "id"), "legacyId"),
            )
            note: str = Field(validation_alias=AliasPath("items", -1, "note"))

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            note: Annotated[str, FromInput("note")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())
        bodies = [
            {"items": [{"id": 7, "note": "fragile"}]},
            {"items": [{"note": "fragile"}], "legacyId": 7},
            {"items": [{"note": "fragile"}]},
        ]

        for body in bodies:
            response = client.post("/items/23", json=body)
            assert response.status_code == 200
            assert response.json() == {"id": 23, "note": "fragile"}

    def test_path_merge_changes_only_the_field_with_a_shared_alias(self):
        class ItemInput(BaseModel):
            id: int = Field(alias="code")
            original: int = Field(alias="code")

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            original: Annotated[int, FromInput("original")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={"code": 17})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "original": 17}

    def test_path_merge_leaves_an_unavailable_alias_path_untouched(self):
        class ItemInput(BaseModel):
            id: int = Field(
                default=0,
                validation_alias=AliasChoices(AliasPath("details", "id"), "wireId"),
            )
            details: str

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[str, FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={"details": "note"})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": "note"}

    def test_path_merge_reuses_validated_defaults(self):
        serials = count(1)

        class ItemInput(BaseModel):
            id: int = 0
            serial: int = Field(default_factory=lambda: next(serials))
            child: "ItemInput | None" = None

            @model_validator(mode="after")
            def check_serial(self) -> Self:
                if self.serial < 1:
                    raise ValueError("serial must be positive")
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            serial: Annotated[int, FromInput("serial")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "serial": 1}
        assert next(serials) == 2

    def test_path_merge_runs_custom_input_initializers(self):
        class ItemInput(BaseModel):
            id: int = Field(default=0, alias="wireId")
            note: str

            def __init__(self, **data):
                data.setdefault("note", "initialized")
                super().__init__(**data)

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            note: Annotated[str, FromInput("note")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        client = make_client(api.as_fastapi())

        response = client.post("/items/23", json={})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "note": "initialized"}

    @pytest.mark.parametrize("wire_key", ["id", "wireId"])
    def test_path_merge_exposes_path_values_to_before_validators(self, wire_key):
        class ItemInput(BaseModel):
            id: int = Field(default=0, alias=wire_key)
            label: str = ""

            @model_validator(mode="before")
            @classmethod
            def derive_label(cls, values):
                return {**values, "label": f"item-{values[wire_key]}"}

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            label: Annotated[str, FromInput("label")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={wire_key: 17})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "label": "item-23"}

    def test_path_merge_takes_precedence_over_normalized_body_id(self):
        class ItemInput(BaseModel):
            id: int = 0

            @model_validator(mode="before")
            @classmethod
            def normalize(cls, values):
                if "legacyId" in values:
                    values["id"] = values.pop("legacyId")
                return values

        class Output(BaseModel):
            id: Annotated[int, FromInput("id")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        client = make_client(api.as_fastapi())
        for body in (
            {"legacyId": 17},
            {"id": 12, "legacyId": 17},
            {"id": "23", "legacyId": 17},
        ):
            response = client.post("/items/23", json=body)
            assert response.status_code == 200
            assert response.json() == {"id": 23}
            assert client.post("/items/invalid", json=body).status_code == 422

    def test_path_merge_allows_normalizing_the_url_id(self):
        class ItemInput(BaseModel):
            id: int = 0

            @model_validator(mode="before")
            @classmethod
            def strip_prefix(cls, values):
                if isinstance(values.get("id"), str):
                    values["id"] = values["id"].removeprefix("item-")
                return values

        class Output(BaseModel):
            id: Annotated[int, FromInput("id")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        client = make_client(api.as_fastapi())
        for body in ({}, {"id": "item-17"}, {"id": "item-23"}):
            response = client.post("/items/item-23", json=body)
            assert response.status_code == 200
            assert response.json() == {"id": 23}

    def test_path_merge_exposes_sibling_alias_paths_to_before_validators(self):
        class ItemInput(BaseModel):
            id: int = Field(validation_alias=AliasPath("items", -1, "id"))
            note: str = Field(validation_alias=AliasPath("items", -1, "note"))

            @model_validator(mode="before")
            @classmethod
            def derive_note(cls, values):
                row = values["items"][-1]
                row["note"] = f"{row['note']}-{row['id']}"
                return values

        class Output(BaseModel):
            id: Annotated[int, FromInput("id")]
            note: Annotated[str, FromInput("note")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"items": [{"id": 17, "note": "item"}]}
        )
        assert response.status_code == 200
        assert response.json() == {"id": 23, "note": "item-23"}

    def test_path_merge_preserves_equal_alias_paths_with_different_indices(self):
        class ItemInput(BaseModel):
            id: int = Field(validation_alias=AliasPath("items", -1, "id"))
            original: int = Field(validation_alias=AliasPath("items", 0, "id"))

        class Output(BaseModel):
            id: Annotated[int, FromInput("id")]
            original: Annotated[int, FromInput("original")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"items": [{"id": 17}]}
        )
        assert response.status_code == 200
        assert response.json() == {"id": 23, "original": 17}

    def test_path_merge_replays_defaults_before_after_validators_transform_them(self):
        serials = count(1)

        class ItemInput(BaseModel):
            id: int = 0
            label: str = Field(default_factory=lambda: f"blue-{next(serials)}")

            @model_validator(mode="after")
            def decorate(self) -> Self:
                self.label += "!"
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            label: Annotated[str, FromInput("label")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "label": "blue-1!"}
        assert next(serials) == 2

    def test_path_merge_replays_nested_default_factories(self):
        serials = count(1)

        class Details(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 0
            details: list[Details]

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[list[dict[str, int]], FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"details": [{}, {}]}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": [{"serial": 1}, {"serial": 2}]}
        assert next(serials) == 3

    def test_failed_path_merge_discards_captured_nested_defaults(self):
        serials = count(1)

        class Details(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 1
            details: list[Details]

            @model_validator(mode="after")
            def check_id(self) -> Self:
                if self.id <= 0:
                    raise ValueError("id must be positive")
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[list[dict[str, int]], FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        with make_client(api.as_fastapi()) as client:
            assert client.post("/items/0", json={"details": [{}]}).status_code == 422
            response = client.post("/items/23", json={"details": [{}, {}]})
        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": [{"serial": 2}, {"serial": 3}]}
        assert next(serials) == 4

    def test_path_merge_keeps_separate_defaults_for_repeated_input(self):
        serials = count(1)

        class Row(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 0
            rows: list[Row]

            @model_validator(mode="before")
            @classmethod
            def expand_rows(cls, values):
                return {**values, "rows": values["rows"] * 2}

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            rows: Annotated[list[dict[str, int]], FromInput("rows")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={"rows": [{}]})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "rows": [{"serial": 1}, {"serial": 2}]}
        assert next(serials) == 3

    def test_path_merge_reuses_defaults_in_rebuilt_nested_input(self):
        serials = count(1)

        class Details(BaseModel):
            name: str
            serial: int = Field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 0
            detail: Details

            @model_validator(mode="before")
            @classmethod
            def normalize(cls, values):
                detail = values["detail"]
                return {**values, "detail": {**detail, "name": detail["name"].strip()}}

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            detail: Annotated[dict[str, str | int], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"detail": {"name": " blue "}}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23, "detail": {"name": "blue", "serial": 1}}
        assert next(serials) == 2

    def test_path_merge_reuses_defaults_in_union_collection(self):
        serials = count(1)

        class Details(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 0
            detail: list[Details] | str

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            detail: Annotated[list[dict[str, int]], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"detail": [{}]}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23, "detail": [{"serial": 1}]}
        assert next(serials) == 2

    def test_path_merge_preserves_registered_nested_model_identity(self):
        class Registered(BaseModel):
            code: int

            @model_validator(mode="wrap")
            @classmethod
            def lookup(cls, value, handler):
                return registry[handler(value).code]

        registry = {7: Registered.model_construct(code=7)}

        class ItemInput(BaseModel):
            id: int = 0
            detail: Registered

            @model_validator(mode="after")
            def check_identity(self) -> Self:
                if self.detail is not registry[self.detail.code]:
                    raise ValueError("expected the registered object")
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"detail": {"code": 7}}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23}

    def test_path_merge_preserves_native_nested_union_selection(self):
        class Short(BaseModel):
            a: int

        class Long(BaseModel):
            a: int
            b: int

        class ItemInput(BaseModel):
            id: int = 0
            details: Short | Long

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[dict[str, int], FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        body = {"details": {"a": 1, "b": 2}}
        expected = ItemInput.model_validate(body).details.model_dump()
        response = make_client(api.as_fastapi()).post("/items/23", json=body)

        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": expected}

    @pytest.mark.parametrize("in_union", [False, True])
    def test_path_merge_preserves_defaults_when_nested_rows_are_filtered(
        self, in_union
    ):
        serials = count(1)

        class Row(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))
            name: str

        row_type = list[Row] | str if in_union else list[Row]

        class ItemInput(BaseModel):
            id: int = 0
            rows: row_type

            @model_validator(mode="before")
            @classmethod
            def filter_rows(cls, values):
                if int(values["id"]) == 23:
                    return {
                        **values,
                        "rows": [
                            row for row in values["rows"] if row["name"] == "keep"
                        ],
                    }
                return values

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            rows: Annotated[list[dict[str, str | int]], FromInput("rows")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"id": 17, "rows": [{"name": "remove"}, {"name": "keep"}]}
        )

        assert response.status_code == 200
        assert response.json() == {"id": 23, "rows": [{"serial": 2, "name": "keep"}]}
        assert next(serials) == 3

    def test_path_merge_preserves_union_scoring_after_filtering(self):
        class Short(BaseModel):
            x: int

        class Long(Short):
            y: int

        class ItemInput(BaseModel):
            id: int = 0
            rows: list[Short] | list[Long]

            @model_validator(mode="before")
            @classmethod
            def filter_rows(cls, values):
                if int(values.get("id", 0)) == 23:
                    return {**values, "rows": values["rows"][1:]}
                return values

        class Output(BaseModel):
            rows: Annotated[list[dict[str, int]], FromInput("rows")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        body = {"rows": [{"x": 1, "y": 1}, {"x": 2, "y": 2}]}
        expected = ItemInput.model_validate({**body, "id": 23}).rows
        response = make_client(api.as_fastapi()).post("/items/23", json=body)
        assert response.status_code == 200
        assert response.json() == {"rows": [row.model_dump() for row in expected]}

    def test_path_merge_rechecks_nested_validator_with_parent_data(self):
        checked_ids = []

        class Detail(BaseModel):
            code: int

            @model_validator(mode="after")
            def check_parent(self, info: ValidationInfo) -> Self:
                parent = getattr(info, "data", None) or {}
                checked_ids.append(parent.get("id"))
                if "id" in parent and self.code != parent["id"]:
                    raise ValueError("code must match parent id")
                return self

        class ItemInput(BaseModel):
            id: int
            detail: Detail

        api = SemblanceAPI()
        api.delete("/items/{id}", input=ItemInput)(lambda: None)
        body = {"id": 17, "detail": {"code": 17}}
        # Earlier Pydantic releases do not expose parent data here. Match the
        # native validator on each version and check it runs in both passes.
        ItemInput.model_validate(body)
        exposes_parent = checked_ids.pop() == 17
        response = make_client(api.as_fastapi()).request(
            "DELETE", "/items/23", json=body
        )
        if exposes_parent:
            assert response.status_code == 422
            assert "code must match parent id" in response.text
            assert checked_ids == [17, 23]
        else:
            assert response.status_code == 204
            assert checked_ids == [None, None]

    def test_nested_field_validation_info_preserves_generated_defaults(self):
        serials = count(1)

        class Detail(BaseModel):
            start: int
            end: int
            serial: int = Field(default_factory=lambda: next(serials))

            @field_validator("end")
            @classmethod
            def check_order(cls, end, info: ValidationInfo):
                if end < info.data["start"]:
                    raise ValueError("invalid interval")
                return end

        class ItemInput(BaseModel):
            id: int = 0
            detail: Detail

        class Output(BaseModel):
            detail: Annotated[dict[str, int], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"detail": {"start": 1, "end": 2}}
        )
        assert response.status_code == 200
        assert response.json()["detail"]["serial"] == 1
        assert next(serials) == 2

    def test_path_merge_reuses_dataclass_default(self):
        serials = count(1)

        @dataclass
        class Detail:
            serial: int = field(default_factory=lambda: next(serials))

        class ItemInput(BaseModel):
            id: int = 0
            detail: Detail

        class Output(BaseModel):
            detail: Annotated[dict[str, int], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={"detail": {}})
        assert response.status_code == 200
        assert response.json() == {"detail": {"serial": 1}}
        assert next(serials) == 2

    def test_path_merge_accepts_nested_model_that_rejects_deepcopy(self):
        class Detail(BaseModel):
            code: int

            def __deepcopy__(self, memo=None):
                raise TypeError("model cannot be copied")

        class ItemInput(BaseModel):
            id: int = 0
            detail: Detail

        class Output(BaseModel):
            detail: Annotated[dict[str, int], FromInput("detail")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=Output)(lambda: None)
        response = make_client(api.as_fastapi()).post(
            "/items/23", json={"detail": {"code": 7}}
        )
        assert response.status_code == 200
        assert response.json() == {"detail": {"code": 7}}

    def test_path_merge_preserves_factory_object_identity(self):
        sentinel = object()

        class ItemInput(BaseModel):
            id: int = 0
            flag: object = Field(default_factory=lambda: sentinel)

            @model_validator(mode="after")
            def check_flag(self) -> Self:
                if self.flag is not sentinel:
                    raise ValueError("invalid sentinel")
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={})

        assert response.status_code == 200
        assert response.json() == {"id": 23}

    def test_path_merge_reuses_nested_models_with_custom_initializers(self):
        serials = count(1)

        class Details(BaseModel):
            serial: int = Field(default_factory=lambda: next(serials))
            label: str = "blue"

            def __init__(self, **data):
                super().__init__(**data)

        class ItemInput(BaseModel):
            id: int = 0
            details: Details

            @model_validator(mode="after")
            def decorate_details(self) -> Self:
                self.details.label += "!"
                return self

        class ItemOutput(BaseModel):
            id: Annotated[int, FromInput("id")]
            details: Annotated[dict[str, int | str], FromInput("details")]

        api = SemblanceAPI()
        api.post("/items/{id}", input=ItemInput, output=ItemOutput)(lambda: None)
        response = make_client(api.as_fastapi()).post("/items/23", json={"details": {}})

        assert response.status_code == 200
        assert response.json() == {"id": 23, "details": {"serial": 1, "label": "blue!"}}
        assert next(serials) == 2

    @pytest.mark.parametrize("method", ["get", "delete"])
    def test_invalid_path_model_returns_422(self, method):
        api = SemblanceAPI()
        if method == "get":
            api.get("/items/{id}", input=PositiveIdPath, output=User)(lambda: None)
        else:
            api.delete("/items/{id}", input=PositiveIdPath)(lambda: None)

        response = getattr(make_client(api.as_fastapi()), method)("/items/-1")

        assert response.status_code == 422
        assert "must be positive" in response.json()["detail"][0]["ctx"]["error"]

    def test_put_returns_generated_response(self):
        api = SemblanceAPI(seed=42)
        api.put("/users/{id}", input=UpdateBody, output=User)(lambda: None)
        client = make_client(api.as_fastapi())
        r = client.put("/users/abc", json={"name": "put-user"})
        assert r.status_code == 200
        assert r.json()["name"] == "put-user"

    def test_patch_returns_generated_response(self):
        api = SemblanceAPI(seed=42)
        api.patch("/users/{id}", input=UpdateBody, output=User)(lambda: None)
        client = make_client(api.as_fastapi())
        r = client.patch("/users/xyz", json={"name": "patch-user"})
        assert r.status_code == 200
        assert r.json()["name"] == "patch-user"

    def test_delete_204_when_no_output(self):
        api = SemblanceAPI()
        api.delete("/users/{id}", input=DeletePathInput)(lambda: None)
        client = make_client(api.as_fastapi())
        r = client.delete("/users/123")
        assert r.status_code == 204

    def test_delete_200_with_output_model(self):
        api = SemblanceAPI(seed=42)
        api.delete("/users/{id}", input=DeletePathInput, output=User)(lambda: None)
        client = make_client(api.as_fastapi())
        r = client.delete("/users/123")
        assert r.status_code == 200
        assert "name" in r.json()

    def test_openapi_path_params_and_delete_204(self):
        api = SemblanceAPI()
        api.get("/users/{id}", input=DeletePathInput, output=User)(lambda: None)
        api.delete("/users/{id}", input=DeletePathInput)(lambda: None)
        spec = api.as_fastapi().openapi()
        get_params = spec["paths"]["/users/{id}"]["get"]["parameters"]
        assert any(p.get("in") == "path" and p.get("name") == "id" for p in get_params)
        assert "204" in spec["paths"]["/users/{id}"]["delete"]["responses"]


class TestRateLimit:
    def test_rate_limit_returns_429_when_exceeded(self):
        api = SemblanceAPI()
        api.get(
            "/limited",
            input=UserQuery,
            output=list[User],
            rate_limit=2,
        )(lambda: None)
        client = make_client(api.as_fastapi())
        assert client.get("/limited?name=a").status_code == 200
        assert client.get("/limited?name=b").status_code == 200
        assert client.get("/limited?name=c").status_code == 429

    @pytest.mark.slow
    def test_rate_limit_allows_after_window(self):
        api = SemblanceAPI()
        api.get(
            "/limited2",
            input=UserQuery,
            output=list[User],
            rate_limit=1,
        )(lambda: None)
        client = make_client(api.as_fastapi())
        assert client.get("/limited2?name=a").status_code == 200
        assert client.get("/limited2?name=b").status_code == 429
        time.sleep(1.1)
        assert client.get("/limited2?name=c").status_code == 200


class TestValidateResponses:
    def test_validate_responses_does_not_raise_on_valid_response(self):
        api = SemblanceAPI(validate_responses=True)
        api.get("/users", input=UserQuery, output=list[User])(lambda: None)
        client = make_client(api.as_fastapi())
        r = client.get("/users?name=alice")
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_validate_responses_raises_on_invalid_output(self):
        api = SemblanceAPI(validate_responses=True)
        api.get("/users", input=UserQuery, output=list[User])(lambda: None)
        client = make_client(api.as_fastapi())

        class BadItem:
            name = 123

        with patch("semblance._execution.build_response", return_value=[BadItem()]):
            with pytest.raises(ValidationError):
                client.get("/users?name=x")


@pytest.mark.parametrize(
    "method,match",
    [
        ("get", "Duplicate GET endpoint"),
        ("post", "Duplicate POST endpoint"),
        ("put", "Duplicate PUT endpoint"),
        ("patch", "Duplicate PATCH endpoint"),
        ("delete", "Duplicate DELETE endpoint"),
    ],
)
def test_duplicate_endpoint_raises(method, match):
    class CreateRequest(BaseModel):
        name: str = "x"

    class UpdateBodyLocal(BaseModel):
        name: str = "x"

    class Item(BaseModel):
        id: str = ""
        name: str = ""

    class PathId(BaseModel):
        id: str = ""

    api = SemblanceAPI()
    if method == "get":
        api.get("/users", input=UserQuery, output=list[User])(lambda: None)
        api.get("/users", input=UserQuery, output=list[User])(lambda: None)
    elif method == "post":
        api.post("/users", input=CreateRequest, output=User)(lambda: None)
        api.post("/users", input=CreateRequest, output=User)(lambda: None)
    elif method == "delete":
        api.delete("/users/{id}", input=PathId)(lambda: None)
        api.delete("/users/{id}", input=PathId)(lambda: None)
    elif method == "put":
        api.put("/users/{id}", input=UpdateBodyLocal, output=Item)(lambda: None)
        api.put("/users/{id}", input=UpdateBodyLocal, output=Item)(lambda: None)
    else:
        api.patch("/users/{id}", input=UpdateBodyLocal, output=Item)(lambda: None)
        api.patch("/users/{id}", input=UpdateBodyLocal, output=Item)(lambda: None)
    with pytest.raises(ValueError, match=match):
        api.as_fastapi()

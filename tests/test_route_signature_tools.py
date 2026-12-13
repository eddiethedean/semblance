"""Exercise request samples, public schemas, and the installed pytest workflow."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

import pytest
from fastapi import Body, Header, Query
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from semblance import FromInput, SemblanceAPI
from semblance.cli import main
from semblance.export import export_fixtures, export_openapi
from semblance.testing import test_client as make_client


class Item(BaseModel):
    sku: str = Field(min_length=1, max_length=8)


class PublicItem(BaseModel):
    order_id: Annotated[int, FromInput("order_id")] = Field(serialization_alias="id")
    sku: Annotated[str, FromInput("sku")]
    notify: Annotated[bool, FromInput("notify")]


property_api = SemblanceAPI()


@property_api.post("/items/{order_id:int}", status_code=202)
def property_item(
    order_id: Annotated[int, PathParam(gt=5, le=10)],
    notify: Annotated[bool, Query(alias="send-notice")],
    data: Annotated[Item, Body(embed=True)],
) -> PublicItem: ...


@property_api.delete("/items/{order_id:int}", status_code=204)
def property_delete(order_id: Annotated[int, PathParam(gt=5, le=10)]) -> None: ...


@pytest.mark.semblance_property_tests(app=f"{__name__}:property_api")
def test_installed_pytest_plugin(
    semblance_api, semblance_client, endpoint_method, endpoint_path
):
    pytest.importorskip("jsonschema")
    from semblance.property_testing import test_endpoint

    spec = semblance_api.get_spec(endpoint_path, endpoint_method)
    assert spec is not None
    test_endpoint(semblance_client, spec=spec)


def test_spec_workflow_reproduces_wire_request_and_checks_status():
    pytest.importorskip("jsonschema")
    from hypothesis import strategies as st

    from semblance.property_testing import test_endpoint

    invalid = SemblanceAPI()

    @invalid.post("/items/{order_id:int}", status_code=200)
    def wrong(
        order_id: Annotated[int, PathParam(gt=5, le=10)],
        notify: Annotated[bool, Query(alias="send-notice")],
        data: Annotated[Item, Body(embed=True)],
    ) -> PublicItem: ...

    spec = property_api.get_spec("/items/{order_id:int}", "POST")
    assert spec is not None
    strategy = st.just(
        {
            "path": {"order_id": 9},
            "query": {"send-notice": True},
            "headers": {"X-Tag": ["one", "two"]},
            "json": {"data": {"sku": "widget"}},
        }
    )
    client = make_client(invalid.as_fastapi())
    with pytest.raises(AssertionError, match="expected 202, got 200") as caught:
        test_endpoint(client, spec=spec, input_strategy=strategy)
    failure = str(caught.value)
    assert "/items/9?send-notice=true" in failure
    assert '"data": {"sku": "widget"}' in failure
    assert "-H 'x-tag: one' -H 'x-tag: two'" in failure
    assert "headers=[('x-tag', 'one'), ('x-tag', 'two')" in failure
    assert "Reproduce with curl" in failure and "Or Python" in failure


def test_spec_generates_finite_json_numbers(monkeypatch):
    from hypothesis import strategies as st

    from semblance.property_testing import test_endpoint

    class Metrics(BaseModel):
        value: float
        samples: list[float]

    api = SemblanceAPI()

    @api.post("/metrics")
    def create(payload: Metrics) -> Item: ...

    # Include non-finite values at the root and inside a container.
    values = [float("inf"), float("-inf"), float("nan"), 1.25]
    from_type = st.from_type

    def sample_numbers(annotation):
        if annotation is float:
            return st.sampled_from(values)
        if annotation == list[float]:
            return st.sampled_from([[value] for value in values])
        return from_type(annotation)

    monkeypatch.setattr(st, "from_type", sample_numbers)
    spec = api.get_spec("/metrics", "POST")
    assert spec is not None
    test_endpoint(make_client(api.as_fastapi()), spec=spec, validate_response=False)


@pytest.mark.parametrize(
    "path",
    [
        "/header",
        "/choice",
        "/query",
        "/group",
        "/bounded",
        "/repeated",
        "/numeric",
        "/binary-header",
        "/repeated-header",
    ],
)
def test_spec_generates_wire_values_for_nullable_parameters(path):
    pytest.importorskip("jsonschema")
    from semblance.property_testing import test_endpoint

    api = SemblanceAPI()

    class Filters(BaseModel):
        region: str | None = Field(alias="region-code")
        sort: str | None = "name"

    @api.get("/header")
    def header(
        region: Annotated[str | None, Header(alias="X-Region")] = None,
    ) -> Item: ...

    @api.get("/choice")
    def choice(region: Annotated[Literal["west", "east"] | None, Header()]) -> Item: ...

    @api.get("/query")
    def query(
        region: Annotated[str | None, Query(alias="region-code")],
        sort: str | None = "name",
    ) -> Item: ...

    @api.get("/group")
    def group(filters: Annotated[Filters, Query()]) -> Item: ...

    @api.get("/bounded")
    def bounded(
        code: Annotated[int | None, Header(gt=0, lt=5)],
        label: Annotated[str | None, Query(min_length=3, max_length=5)],
        region: Annotated[str | None, Query(pattern=r"^[A-Z]{2}$")],
    ) -> Item: ...

    @api.get("/repeated")
    def repeated(
        regions: Annotated[list[str] | None, Query(alias="region-code")],
    ) -> Item: ...

    @api.get("/numeric")
    def numeric(
        count: Annotated[int | None, Query(gt=-20_000, lt=20_000, multiple_of=9_973)],
        ratio: Annotated[float | None, Query(allow_inf_nan=False)],
        increment: Annotated[float | None, Query(gt=0.1, le=1.0, multiple_of=0.3)],
    ) -> Item: ...

    @api.get("/binary-header")
    def binary_header(
        token: Annotated[bytes | None, Header(min_length=1, max_length=8)],
    ) -> Item: ...

    @api.get("/repeated-header")
    def repeated_header(
        values: Annotated[list[int] | None, Header(alias="X-Value", min_length=2)],
        tags: Annotated[list[str] | None, Header(alias="X-Tag", min_length=2)],
    ) -> Item: ...

    spec = api.get_spec(path, "GET")
    assert spec is not None
    test_endpoint(make_client(api.as_fastapi()), spec=spec)


def test_spec_can_generate_explicit_json_null():
    from hypothesis import find

    from semblance._request_samples import prepare_sample
    from semblance.property_testing import _strategy_for_spec

    class Payload(BaseModel):
        region: str | None

    api = SemblanceAPI()

    @api.post("/sample")
    def create(payload: Payload) -> Item: ...

    spec = api.get_spec("/sample", "POST")
    assert spec is not None
    sample = find(
        _strategy_for_spec(spec), lambda value: value["json"]["region"] is None
    )
    request = prepare_sample(spec.path, sample)
    assert request.content == '{"region": null}'
    assert (
        make_client(api.as_fastapi()).post(request.url, **request.kwargs()).status_code
        == 200
    )


def test_fixtures_cli_and_python_use_wire_operation_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.route_signatures.app import app

    samples = Path("examples/route_signatures/requests.json")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "semblance",
            "export",
            "fixtures",
            "examples.route_signatures.app:app",
            "--requests",
            str(samples),
            "-o",
            str(tmp_path),
        ],
    )
    main()
    assert (
        json.loads((tmp_path / "orders_order_id_items_POST.json").read_text())[
            "order_id"
        ]
        == 42
    )
    assert (tmp_path / "sandbox_status_GET.json").exists()
    assert json.loads((tmp_path / "lookup_id_GET.json").read_text()) == {"id": 42}
    assert (
        "GET /orders/{order_id}/status: missing path parameter"
        in capsys.readouterr().err
    )

    requests = json.loads(samples.read_text())
    requests["GET /sandbox/status"] = {"headers": {"x-TENANT": "outside"}}
    del requests["POST /orders/{order_id}/items"]["query"]
    unrelated = tmp_path / "other.json"
    unrelated.write_text("{}")
    export_fixtures(app, tmp_path, requests=requests)
    errors = capsys.readouterr().err
    assert "GET /sandbox/status: HTTP 403" in errors
    assert "POST /orders/{order_id}/items: missing query parameter 'notify'" in errors
    assert not (tmp_path / "sandbox_status_GET.json").exists()
    assert not (tmp_path / "orders_order_id_items_POST.json").exists()
    assert unrelated.exists() and (tmp_path / "lookup_id_GET.json").exists()


def test_fixture_examples_defaults_collision_and_declared_status(tmp_path):
    sample_api = SemblanceAPI()

    @sample_api.post("/sample/{order_id}", status_code=202)
    def sample(
        order_id: Annotated[int, PathParam(examples=[8])],
        notify: Annotated[bool, Query(alias="send-notice")] = True,
        data: Annotated[
            Item,
            Body(
                embed=True,
                openapi_examples={"standard": {"value": {"data": {"sku": "widget"}}}},
            ),
        ] = Item(sku="default"),
    ) -> PublicItem: ...

    @sample_api.delete("/sample", status_code=204)
    def delete() -> None: ...

    app = sample_api.as_fastapi()
    schema = export_openapi(app, include_examples=True)
    body = schema["paths"]["/sample/{order_id}"]["post"]["responses"]["202"]["content"][
        "application/json"
    ]
    assert body["example"] == {"id": 8, "sku": "widget", "notify": True}

    requests = {
        "POST /sample/{order_id}": {
            "path": {"order_id": 9},
            "query": {"send-notice": False},
            "json": {"data": {"sku": "book"}},
        }
    }
    export_fixtures(app, tmp_path, requests=requests)
    assert json.loads((tmp_path / "sample_order_id_POST.json").read_text()) == {
        "id": 9,
        "sku": "book",
        "notify": False,
    }
    assert json.loads((tmp_path / "sample_DELETE.json").read_text()) == {"status": 204}
    assert (
        "example"
        not in app.openapi()["paths"]["/sample/{order_id}"]["post"]["responses"]["202"][
            "content"
        ]["application/json"]
    )

    @sample_api.get("/another/path")
    def nested() -> Item: ...

    @sample_api.get("/another_path")
    def flat() -> Item: ...

    with pytest.raises(ValueError, match="filename collision"):
        export_fixtures(sample_api.as_fastapi(), tmp_path)
    assert (tmp_path / "sample_order_id_POST.json").exists()


def test_fixture_required_header_uses_documented_example(tmp_path):
    api = SemblanceAPI()

    @api.get("/sample")
    def sample(sku: Annotated[str, Header(alias="X-SKU", examples=["widget"])]) -> Item:
        raise AssertionError("declaration called")

    export_fixtures(api.as_fastapi(), tmp_path)
    assert (tmp_path / "sample_GET.json").exists()


@pytest.mark.parametrize("use_examples", [False, True])
def test_fixtures_send_repeated_headers(tmp_path, use_examples):
    class Selection(BaseModel):
        values: Annotated[list[int], FromInput("values")]

    api = SemblanceAPI()

    @api.get("/sample")
    def sample(
        values: Annotated[list[int], Header(alias="X-Value", examples=[[1, 2]])],
    ) -> Selection: ...

    requests = (
        None if use_examples else {"GET /sample": {"headers": {"X-Value": ["1", "2"]}}}
    )
    export_fixtures(api.as_fastapi(), tmp_path, requests=requests)
    assert json.loads((tmp_path / "sample_GET.json").read_text()) == {"values": [1, 2]}


def test_native_and_generated_examples_are_runnable(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.route_signatures.policy_app import native_app, simulated_app

    path = "/orders/42/status"
    for app in (native_app, simulated_app):
        client = make_client(app)
        assert client.get(path).status_code == 401
        response = client.get(path, headers={"X-Order-Key": "fixture-reader"})
        assert response.status_code == 200 and set(response.json()) == {
            "order_id",
            "status",
        }
        assert (
            client.get(
                "/orders/43/status", headers={"X-Order-Key": "fixture-reader"}
            ).status_code
            == 403
        )


@pytest.mark.parametrize("conflicting", [False, True])
def test_validate_command_reports_collection_identity_errors(
    conflicting, monkeypatch, capsys
):
    api = SemblanceAPI(stateful=True)

    @api.post("/orders")
    def create(payload: Item) -> Item: ...

    @api.get("/orders/{order_id:int}")
    def read(order_id: int) -> Item: ...

    if conflicting:

        @api.delete("/orders/{id:int}", status_code=204)
        def delete(id: int) -> None: ...

    message = (
        "conflicting item ID fields"
        if conflicting
        else "the response model must declare 'order_id'"
    )
    with pytest.raises(ValueError, match=message):
        api.as_fastapi()
    monkeypatch.setattr("semblance.cli._load_target", lambda name: api)
    monkeypatch.setattr(sys, "argv", ["semblance", "validate", "orders:api"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    stderr = capsys.readouterr().err
    assert message in stderr
    assert "POST /orders" in stderr and "GET /orders/{order_id:int}" in stderr
    if conflicting:
        assert "DELETE /orders/{id:int}" in stderr


def test_validate_rejects_converter_routes_with_the_same_openapi_operation(
    monkeypatch, capsys
):
    api = SemblanceAPI()

    @api.get("/orders/{id:int}")
    def by_number(id: int) -> Item: ...

    @api.get("/orders/{id}")
    def by_name(id: str) -> Item: ...

    message = (
        "Conflicting GET endpoints '/orders/{id:int}' and '/orders/{id}' "
        "share the OpenAPI path '/orders/{id}'."
    )
    with pytest.raises(ValueError) as exc:
        api.as_fastapi()
    assert str(exc.value) == message
    monkeypatch.setattr("semblance.cli._load_target", lambda name: api)
    monkeypatch.setattr(sys, "argv", ["semblance", "validate", "orders:api"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert message in capsys.readouterr().err


def test_validate_reports_invalid_paths_and_continues(monkeypatch, capsys):
    specs = [
        SimpleNamespace(path=path, methods=["GET"])
        for path in ("/orders/{id:missing}", "/orders/{id}/{id}", "/other", "/other")
    ]
    target = SimpleNamespace(get_endpoint_specs=lambda: specs)
    monkeypatch.setattr("semblance.cli._load_target", lambda name: target)
    monkeypatch.setattr(sys, "argv", ["semblance", "validate", "orders:api"])

    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    diagnostics = capsys.readouterr().err
    assert "GET /orders/{id:missing}: Unknown path convertor" in diagnostics
    assert "GET /orders/{id}/{id}: Duplicated param name" in diagnostics
    assert "Duplicate GET endpoint registered for path '/other'" in diagnostics

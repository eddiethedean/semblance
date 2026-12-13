"""Route contract regressions shared by the development and minimum FastAPI jobs."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Annotated

import pytest
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Path, Query, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from semblance import FromInput, SemblanceAPI
from semblance.testing import test_client as make_client


class Label(BaseModel):
    label: Annotated[str, FromInput("label")]


class IdResult(BaseModel):
    id: Annotated[int, FromInput("id")]


class CountQuery(BaseModel):
    limit: int = Field(8, alias="per-page", ge=1, le=20)
    order: str = Field("newest", min_length=2)


class StrictQuery(CountQuery):
    model_config = ConfigDict(extra="forbid")


class Input(BaseModel):
    label: str = "sample"


def test_scalar_and_empty_routes_publish_the_fastapi_contract():
    api = SemblanceAPI(validate_links=True)

    @api.get("/orders/{id:int}", list_count="limit")
    def orders(
        id: Annotated[int, Path(gt=0)], limit: Annotated[int, Query(ge=1, le=20)] = 10
    ) -> list[IdResult]:
        raise AssertionError("declaration called")

    @api.get("/empty", status_code=204)
    def empty() -> None:
        raise AssertionError("declaration called")

    @api.post("/override", status_code=201, response_model=Label)
    def override(item: Annotated[Input, Body(embed=True)]) -> "UnusedReturn":  # noqa: F821
        raise AssertionError("declaration called")

    app = api.as_fastapi()
    paths = app.openapi()["paths"]
    client = make_client(app)
    assert client.get("/orders/0042?limit=3").json() == [{"id": 42}] * 3
    assert client.get("/orders/42?limit=21").status_code == 422
    assert (
        paths["/orders/{id}"]["get"]["parameters"][0]["schema"]["exclusiveMinimum"] == 0
    )
    assert paths["/orders/{id}"]["get"]["parameters"][1]["schema"]["default"] == 10
    assert api.get_spec("/orders/{id:int}", "GET") is not None
    assert orders.__name__ == "orders"
    assert client.get("/empty").content == b""
    assert "requestBody" not in paths["/empty"]["get"]
    assert "content" not in paths["/empty"]["get"]["responses"]["204"]
    response = client.post("/override", json={"item": {"label": "saved"}})
    assert response.status_code == 201
    assert response.json() == {"label": "saved"}
    assert "201" in paths["/override"]["post"]["responses"]


@pytest.mark.parametrize("with_dependency", [False, True])
def test_grouped_query_alias_constraints_and_schema(with_dependency):
    seen = []

    def trace(trace_id: Annotated[str, Query(alias="trace-id")]) -> None:
        seen.append(trace_id)

    api = SemblanceAPI()

    @api.get(
        "/items",
        list_count="limit",
        dependencies=[Depends(trace)] if with_dependency else [],
    )
    def items(filters: Annotated[CountQuery, Query()]) -> list[IdResult]:
        raise AssertionError("declaration called")

    app = api.as_fastapi()
    client = make_client(app)
    trace_query = "&trace-id=test" if with_dependency else ""
    assert len(client.get(f"/items?per-page=3{trace_query}").json()) == 3
    assert len(client.get(f"/items?order=oldest{trace_query}").json()) == 8
    assert client.get(f"/items?per-page=21{trace_query}").status_code == 422
    if with_dependency:
        assert seen and all(value == "test" for value in seen)
    params = {
        param["name"]: param
        for param in app.openapi()["paths"]["/items"]["get"]["parameters"]
    }
    assert set(params) == (
        {"per-page", "order", "trace-id"} if with_dependency else {"per-page", "order"}
    )
    assert not params["per-page"]["required"]
    assert params["per-page"]["schema"]["minimum"] == 1
    assert params["per-page"]["schema"]["maximum"] == 20
    assert params["per-page"]["schema"]["default"] == 8
    if with_dependency:
        assert params["trace-id"]["required"]


def test_registration_errors_leave_builder_empty():
    api = SemblanceAPI()

    def bare(query: CountQuery) -> IdResult: ...
    def strict(query: Annotated[StrictQuery, Query()]) -> IdResult: ...
    def wrong_alias(id: Annotated[int, Path(alias="other")]) -> IdResult: ...
    def absent() -> IdResult: ...
    def empty() -> None: ...
    def legacy_missing(guard: "MissingAnnotation") -> "MissingReturn": ...  # noqa: F821
    def guard(q: int) -> None: ...
    def ambiguous(label: str, payload: Input) -> Label: ...
    def both(query: Annotated[str, Query()]) -> Label: ...

    cases = [
        (api.get("/bad", output=list[None]), absent, "Pydantic response model"),
        (api.get("/bare"), bare, "Query"),
        (api.get("/strict", dependencies=[Depends(guard)]), strict, "extra"),
        (api.get("/items/{id}"), wrong_alias, "path template"),
        (api.get("/items/{id}"), absent, "typed path"),
        (api.get("/empty"), empty, "status_code=204"),
        (api.get("/reset", status_code=205), absent, "2xx"),
        (api.get("/bad", response_model=None), absent, "status_code=204"),
        (api.get("/bad", output=Label, response_model=Label), absent, "choose output"),
        (api.get("/bad", status_code=204), absent, "empty response"),
        (
            api.get("/legacy", input=Input, output=Label),
            legacy_missing,
            "parameter 'guard'",
        ),
        (api.post("/bad"), ambiguous, "ambiguous simulation field"),
        (api.get("/bad", input=Input), both, "alongside input="),
    ]
    for decorator, declaration, diagnostic in cases:
        with pytest.raises(TypeError, match=diagnostic):
            decorator(declaration)
    assert api.get_endpoint_specs() == []


@pytest.mark.parametrize("validate_links", [False, True])
def test_inferred_routes_reject_underscore_prefixed_input_names(validate_links):
    class Result(BaseModel):
        id: Annotated[int, FromInput("_id")]

    def path_input(_id: int) -> Result: ...
    def query_input(_id: Annotated[int, Query(alias="id")]) -> Result: ...

    api = SemblanceAPI(validate_links=validate_links)
    for path, declaration in [
        ("/items/{_id}", path_input),
        ("/items", query_input),
    ]:
        with pytest.raises(TypeError, match="inferred request field '_id'.*underscore"):
            api.get(path)(declaration)
        assert api.get_spec(path, "GET") is None
    assert api.get_endpoint_specs() == []


def test_delete_required_optional_embedded_and_legacy_body():
    api = SemblanceAPI()

    @api.delete("/required")
    def required(payload: Input) -> Label: ...

    @api.delete("/embedded")
    def embedded(payload: Annotated[Input, Body(embed=True)]) -> Label: ...

    @api.delete("/optional")
    def optional(
        payload: Annotated[Input | None, Body(embed=True)] = None,
    ) -> Label: ...

    @api.delete("/without", status_code=204)
    def without() -> None: ...

    @api.delete("/legacy", input=Input)
    def legacy() -> Label: ...

    app = api.as_fastapi()
    paths = app.openapi()["paths"]
    client = make_client(app)
    assert client.request("DELETE", "/required", json={"label": "hello"}).json() == {
        "label": "hello"
    }
    assert client.delete("/required").status_code == 422
    assert (
        client.request("DELETE", "/embedded", json={"label": "hello"}).status_code
        == 422
    )
    assert client.request(
        "DELETE", "/embedded", json={"payload": {"label": "hello"}}
    ).json() == {"label": "hello"}
    assert client.delete("/optional").status_code == 200
    assert client.request(
        "DELETE", "/optional", json={"payload": {"label": "hello"}}
    ).json() == {"label": "hello"}
    assert (
        client.delete("/without").status_code
        == client.delete("/legacy").status_code
        == 204
    )
    assert paths["/required"]["delete"]["requestBody"]["required"]
    assert paths["/embedded"]["delete"]["requestBody"]["required"]
    assert not paths["/optional"]["delete"]["requestBody"].get("required", False)
    assert "requestBody" not in paths["/without"]["delete"]


def test_dependency_graph_body_and_mounted_overrides():
    hits = []

    async def shared(payload: Annotated[Input, Body(embed=True)]) -> str:
        hits.append(payload.label)
        return payload.label

    def left(value: Annotated[str, Depends(shared)]) -> str:
        return value

    def right(value: str = Depends(shared)) -> str:
        return value

    def guard(tenant: Annotated[str, Header(alias="X-Tenant")]) -> None:
        if tenant != "sandbox":
            raise HTTPException(403)

    api = SemblanceAPI()

    @api.post(
        "/items",
        dependencies=[
            Depends(left),
            Depends(right),
            Depends(shared, use_cache=False),
            Depends(guard),
        ],
    )
    def items() -> IdResult:
        raise AssertionError("declaration called")

    def other(input: Annotated[Input, Body()]) -> None: ...
    def own(payload: Input) -> Label: ...

    with pytest.raises(TypeError, match=r"single JSON body.*shared.payload"):
        api.post("/bad", dependencies=[Depends(left)])(own)
    with pytest.raises(
        TypeError, match=r"single JSON body.*shared.payload.*other.input"
    ):
        api.post("/bad", dependencies=[Depends(left), Depends(other)])(items)

    parent = FastAPI()
    child = api.mount_into(parent, "/simulation")
    parent.dependency_overrides[guard] = lambda: None
    app_path = "/simulation/items"
    client = make_client(parent)
    assert client.post(app_path, json={"payload": {"label": "sent"}}).status_code == 422
    assert (
        client.post(
            app_path, headers={"X-Tenant": "other"}, json={"payload": {"label": "sent"}}
        ).status_code
        == 403
    )
    hits.clear()
    child.dependency_overrides[guard] = lambda: None
    assert client.post(app_path, json={"payload": {"label": "sent"}}).status_code == 200
    assert hits == ["sent", "sent"]
    child.dependency_overrides.clear()
    assert client.post(app_path).status_code == 422
    operation = child.openapi()["paths"]["/items"]["post"]
    assert operation["requestBody"]["required"]
    assert operation["parameters"][0]["name"] == "X-Tenant"
    spec = api.get_spec("/items", "POST")
    assert spec is not None and spec.input_model.model_fields == {}


class Order(BaseModel):
    order_id: Annotated[int, FromInput("order_id")] = Field(serialization_alias="id")
    label: Annotated[str, FromInput("label")]


class OrderInput(Input):
    order_id: int


def test_stateful_collection_identity_and_converter_round_trip():
    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.get("/orders/{order_id:int}")
    def get(order_id: Annotated[int, Path(gt=0)]) -> Order: ...

    @api.patch("/orders/{order_id:int}", status_code=202)
    def patch(order_id: int, payload: Input) -> Order: ...

    @api.delete("/orders/{order_id:int}", status_code=204)
    def delete(order_id: int) -> None: ...

    @api.get("/orders")
    def ls() -> list[Order]: ...

    client = make_client(api.as_fastapi())
    assert (
        client.post("/orders", json={"order_id": 0, "label": "bad"}).status_code == 422
    )
    assert client.get("/orders").json() == []
    response = client.post("/orders", json={"order_id": 42, "label": "first"})
    assert response.status_code == 201 and response.json() == {
        "id": 42,
        "label": "first",
    }
    assert client.get("/orders/42").json() == response.json()
    duplicate = client.post("/orders", json={"order_id": 42, "label": "duplicate"})
    assert duplicate.status_code == 409
    assert client.get("/orders/42").json() == response.json()
    patched = client.patch("/orders/0042", json={"label": "second"})
    assert patched.status_code == 202 and patched.json() == {
        "id": 42,
        "label": "second",
    }
    assert client.get("/orders/42").json() == patched.json()
    assert client.delete("/orders/0042").content == b""
    assert client.get("/orders").json() == []


def test_two_apps_commit_only_one_concurrent_create_for_a_collection_id():
    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.get("/orders/{order_id:int}")
    def read(order_id: int) -> Order: ...

    @api.get("/orders")
    def records() -> list[Order]: ...

    start = Barrier(2, timeout=10)

    def submit(client, label):
        start.wait()
        return client.post("/orders", json={"order_id": 42, "label": label})

    with (
        make_client(api.as_fastapi()) as first,
        make_client(api.as_fastapi()) as second,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        requests = [
            pool.submit(submit, first, "first"),
            pool.submit(submit, second, "second"),
        ]
        responses = sorted(
            (request.result(timeout=10) for request in requests),
            key=lambda response: response.status_code,
        )
        assert [response.status_code for response in responses] == [201, 409]
        assert first.get("/orders").json() == [responses[0].json()]
        assert second.get("/orders/42").json() == responses[0].json()


@pytest.mark.parametrize("register_get_first", [False, True])
def test_inferred_create_and_legacy_converter_get_share_identity(register_get_first):
    class Empty(BaseModel):
        pass

    api = SemblanceAPI(stateful=True, seed=42)

    def create(payload: OrderInput) -> Order: ...

    def get(): ...

    register_post = api.post("/orders", status_code=201)
    register_get = api.get("/orders/{order_id:int}", input=Empty, output=Order)
    if register_get_first:
        register_get(get)
        register_post(create)
    else:
        register_post(create)
        register_get(get)

    client = make_client(api.as_fastapi())
    response = client.post("/orders", json={"order_id": 23, "label": "first"})
    assert response.status_code == 201
    expected = {"id": 23, "label": "first"}
    assert response.json() == expected
    assert client.get("/orders/23").json() == expected
    assert client.get("/orders/0023").json() == expected
    assert client.get("/orders/999").status_code == 404

    duplicate = client.post("/orders", json={"order_id": 23, "label": "duplicate"})
    assert duplicate.status_code == 409
    assert client.get("/orders/23").json() == expected


def test_stateful_id_validation_and_serialization_happen_before_commit():
    class Fragile(BaseModel):
        id: int = 42
        label: Annotated[str, FromInput("label")]

        @field_serializer("label")
        def serialize_label(self, value: str) -> str:
            if value == "fail":
                raise ValueError("cannot serialize")
            return value

    api = SemblanceAPI(stateful=True)

    @api.post("/records")
    def create(payload: Input) -> Fragile: ...
    @api.get("/records/{id}")
    def get(id: int) -> Fragile: ...
    @api.get("/records")
    def ls() -> list[Fragile]: ...
    @api.put("/records/{id}")
    def put(id: int, payload: Input) -> Fragile: ...
    @api.patch("/records/{id}")
    def patch(id: int, payload: Input) -> Fragile: ...

    client = make_client(api.as_fastapi(), raise_server_exceptions=False)
    assert client.post("/records", json={"label": "fail"}).status_code == 500
    assert client.get("/records").json() == []
    assert client.put("/records/0042", json={"label": "ok"}).json()["id"] == 42
    for method in ("PUT", "PATCH"):
        assert (
            client.request(method, "/records/0042", json={"label": "fail"}).status_code
            == 500
        )
        assert client.get("/records/42").json() == {"id": 42, "label": "ok"}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_stateful_item_write_checks_serialized_id_before_commit(method):
    class Record(BaseModel):
        id: Annotated[int, FromInput("id")] = Field(serialization_alias="publicId")
        label: Annotated[str, FromInput("label")]

        @field_serializer("id")
        def serialize_id(self, value: int) -> int:
            return value + 1 if self.label == "bad-id" else value

    api = SemblanceAPI(stateful=True)

    @api.get("/records/{id:int}")
    def get(id: int) -> Record: ...

    @api.put("/records/{id:int}")
    def write(id: int, payload: Input) -> Record: ...

    if method != "PUT":
        getattr(api, method.lower())("/records/{id:int}")(write)

    client = make_client(api.as_fastapi())
    item_url = "/records/42"
    if method == "PATCH":
        assert client.put(item_url, json={"label": "original"}).status_code == 200
    response = client.request(method, item_url, json={"label": "bad-id"})
    assert response.status_code == 422
    assert "Serialized ID" in response.json()["detail"]
    assert client.get("/records/43").status_code == 404
    current = client.get(item_url)
    if method == "PATCH":
        assert current.json() == {"publicId": 42, "label": "original"}
    else:
        assert current.status_code == 404
    retry = client.request(method, item_url, json={"label": "updated"})
    assert retry.status_code == 200
    assert (
        retry.json()
        == client.get(item_url).json()
        == {
            "publicId": 42,
            "label": "updated",
        }
    )


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize("hide_id", [False, True])
def test_stateful_item_write_checks_public_id_without_item_get(method, hide_id):
    class Record(BaseModel):
        id: int = Field(exclude=hide_id, serialization_alias="publicId")
        label: Annotated[str, FromInput("label")]

        @field_serializer("id")
        def serialize_id(self, value: int) -> int:
            return value + 1 if self.label == "changed-id" else value

    api = SemblanceAPI(stateful=True)

    @api.put("/records/{id:int}")
    def write(id: int, payload: Input) -> Record: ...

    api.patch("/records/{id:int}")(write)

    @api.get("/records")
    def records() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    url = "/records/42"
    created = client.put(url, json={"label": "original"})
    original: dict[str, str | int] = {"label": "original"}
    if not hide_id:
        original["publicId"] = 42
    assert created.status_code == 200
    assert created.json() == original

    changed = client.request(method, url, json={"label": "changed-id"})
    if hide_id:
        assert changed.status_code == 200
        assert changed.json() == {"label": "changed-id"}
        assert client.get("/records").json() == [changed.json()]
    else:
        assert changed.status_code == 422
        assert "Serialized ID" in changed.json()["detail"]
        assert client.get("/records").json() == [original]


def test_stateful_item_write_uses_item_get_binding_for_public_id():
    class Record(BaseModel):
        id: int

        @field_serializer("id")
        def serialize_id(self, value: int) -> str:
            return f"{value:04d}"

    api = SemblanceAPI(stateful=True)

    @api.get("/records/{id}")
    def get(id: str) -> Record: ...

    @api.put("/records/{id}")
    def put(id: int) -> Record: ...

    client = make_client(api.as_fastapi())
    assert client.put("/records/42").status_code == 422
    assert client.get("/records/42").status_code == 404


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("hide_id", [False, True])
def test_stateful_item_create_rejects_id_collision_with_get_binding(method, hide_id):
    class Payload(Input):
        id: str | int

    class Record(BaseModel):
        id: Annotated[str | int, FromInput("id")] = Field(exclude=hide_id)
        label: Annotated[str, FromInput("label")]

    api = SemblanceAPI(stateful=True)

    @api.post("/records")
    def create(data: Payload) -> Record: ...

    @api.get("/records/{id}")
    def get(id: float) -> Record: ...

    @api.get("/records")
    def ls() -> list[Record]: ...

    @getattr(api, method.lower())("/records/{id}")
    def write(id: int, data: Input) -> Record: ...

    client = make_client(api.as_fastapi())
    original = client.post("/records", json={"id": "1.0", "label": "first"})
    assert original.status_code == 200
    response = client.request(method, "/records/1", json={"label": "duplicate"})
    assert response.status_code == 409
    assert client.get("/records/1").json() == original.json()
    assert client.get("/records").json() == [original.json()]


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
def test_stateful_item_replacement_can_keep_the_same_public_id(method):
    class Record(BaseModel):
        id: int
        label: Annotated[str, FromInput("label")]

    api = SemblanceAPI(stateful=True)

    @api.put("/records/{id}")
    def write(id: int, data: Input) -> Record: ...

    api.patch("/records/{id}")(write)

    @api.get("/records/{id}")
    def get(id: float) -> Record: ...

    client = make_client(api.as_fastapi())
    assert client.put("/records/1", json={"label": "first"}).status_code == 200
    response = client.request(method, "/records/1", json={"label": "updated"})
    assert response.status_code == 200
    assert client.get("/records/1").json() == {"id": 1, "label": "updated"}


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize(
    ("tenant_template", "tenant", "shadow_tenant"),
    [
        ("{tenant}", "demo", None),
        ("{tenant}", "demo", "demo"),
        ("{tenant:int}", "007", "007"),
        ("{tenant:int}", "007", "7"),
    ],
)
def test_stateful_write_resolves_get_under_router_prefix(
    method, tenant_template, tenant, shadow_tenant
):
    from fastapi import APIRouter

    api = SemblanceAPI(stateful=True)

    @api.put("/records/{id}")
    def write(id: int) -> IdResult: ...

    @api.get("/records/{id}")
    def get(id: int) -> IdResult: ...

    @api.post("/records", status_code=201)
    def create(payload: IdResult) -> IdResult: ...

    @api.get("/records")
    def records() -> list[IdResult]: ...

    parent = FastAPI()
    if shadow_tenant is not None:
        parent.get(f"/api/v1/{shadow_tenant}/records/42")(lambda: {"source": "parent"})
    nested = APIRouter()
    nested.include_router(api.as_fastapi().router, prefix=f"/v1/{tenant_template}")
    parent.include_router(nested, prefix="/api")

    client = make_client(parent)
    collection = f"/api/v1/{tenant}/records"
    path = f"{collection}/42"
    written = (
        client.post(collection, json={"id": 42})
        if method == "POST"
        else client.put(path)
    )
    if shadow_tenant == tenant:
        assert written.status_code == 422
        assert client.get(path).json() == {"source": "parent"}
        assert client.get(collection).json() == []
    else:
        assert written.status_code == (201 if method == "POST" else 200)
        assert client.get(path).json() == written.json() == {"id": 42}


def test_rendered_write_preserves_dependency_headers_and_cookies():
    def add_headers(response: Response) -> None:
        response.headers["X-Trace"] = "sample"
        response.headers.append("X-Tag", "one")
        response.headers.append("X-Tag", "two")
        response.set_cookie("first", "1")
        response.set_cookie("second", "2")

    api = SemblanceAPI(stateful=True)

    @api.post("/records", dependencies=[Depends(add_headers)], status_code=201)
    def create(payload: OrderInput) -> Order: ...

    client = make_client(api.as_fastapi())
    response = client.post("/records", json={"order_id": 42, "label": "sample"})
    assert response.status_code == 201
    assert response.headers["X-Trace"] == "sample"
    assert response.headers.get_list("X-Tag") == ["one", "two"]
    assert response.cookies["first"] == "1"
    assert response.cookies["second"] == "2"
    assert response.json() == {"id": 42, "label": "sample"}


@pytest.mark.parametrize("legacy_reader", [False, True])
@pytest.mark.parametrize("public_id", ["order-3", 4, "3", "03"])
def test_collection_post_checks_the_serialized_id_before_commit(
    public_id, legacy_reader
):
    class CreateInput(BaseModel):
        id: int

    class ReaderInput(BaseModel):
        id: int | None = None

    serialized_ids = []

    class Record(BaseModel):
        id: Annotated[int, FromInput("id")] = Field(serialization_alias="publicId")

        @field_serializer("id")
        def serialize_id(self, value: int) -> str | int:
            serialized_ids.append(value)
            return public_id

    api = SemblanceAPI(stateful=True)

    @api.post("/records", status_code=201)
    def create(payload: CreateInput) -> Record: ...

    def get(id: int) -> Record: ...

    if legacy_reader:
        api.get("/records/{id}", input=ReaderInput, output=Record)(get)
    else:
        api.get("/records/{id}")(get)

    @api.get("/records")
    def ls() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    response = client.post("/records", json={"id": 3})
    assert serialized_ids == [3]
    if public_id == "3" or (public_id == "03" and not legacy_reader):
        assert response.status_code == 201
        expected = {"publicId": public_id}
        assert response.json() == expected
        assert client.get(f"/records/{response.json()['publicId']}").json() == expected
    else:
        assert response.status_code == 422
        assert client.get("/records").json() == []


@pytest.mark.parametrize("hide_id", [False, True])
def test_collection_post_rejects_ids_that_coerce_to_an_existing_record(hide_id):
    class Payload(BaseModel):
        id: int | str
        label: str

    class Record(BaseModel):
        id: Annotated[int | str, FromInput("id")] = Field(exclude=hide_id)
        label: Annotated[str, FromInput("label")]

    api = SemblanceAPI(stateful=True)

    @api.post("/records")
    def create(payload: Payload) -> Record: ...

    @api.get("/records/{id}")
    def get(id: float) -> Record: ...

    @api.get("/records")
    def ls() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    first = {"id": "1.0", "label": "first"}
    expected = {"label": "first"} if hide_id else first
    assert client.post("/records", json=first).json() == expected
    assert client.post("/records", json={"id": 1, "label": "second"}).status_code == 409
    assert client.get("/records/1").json() == expected
    assert client.get("/records").json() == [expected]


@pytest.mark.parametrize("hide_id", [False, True])
def test_collection_post_uses_stored_id_without_item_get(hide_id):
    class CreateInput(BaseModel):
        id: int

    class Record(BaseModel):
        id: Annotated[int, FromInput("id")] = Field(
            exclude=hide_id, serialization_alias="publicId"
        )

        @field_serializer("id")
        def serialize_id(self, value: int) -> int:
            return value + 1

    api = SemblanceAPI(stateful=True)

    @api.post("/records", status_code=201)
    def create(payload: CreateInput) -> Record: ...

    @api.put("/records/{id:int}")
    def write(id: int) -> Record: ...

    @api.get("/records")
    def records() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    result = client.post("/records", json={"id": 42})
    expected = {} if hide_id else {"publicId": 43}
    assert result.status_code == 201
    assert result.json() == expected
    assert client.post("/records", json={"id": 42}).status_code == 409
    assert client.get("/records").json() == [expected]


@pytest.mark.parametrize("shadow_on_parent", [False, True])
def test_collection_post_checks_the_route_that_matches_the_public_id(shadow_on_parent):
    class Payload(BaseModel):
        id: str

    class Record(BaseModel):
        id: Annotated[str, FromInput("id")]

    api = SemblanceAPI(stateful=True)
    app = FastAPI()

    def current() -> None: ...

    if shadow_on_parent:
        app.get("/mock/records/current", status_code=204)(current)
    else:
        api.get("/records/current", status_code=204)(current)

    @api.post("/records")
    def create(payload: Payload) -> Record: ...

    @api.get("/records/{id}")
    def get(id: str) -> Record: ...

    @api.get("/records")
    def ls() -> list[Record]: ...

    api.mount_into(app, "/mock")
    client = make_client(app)
    assert client.get("/mock/records/current").status_code == 204
    assert client.post("/mock/records", json={"id": "current"}).status_code == 422
    assert client.get("/mock/records").json() == []
    assert client.post("/mock/records", json={"id": "other"}).status_code == 200
    assert client.get("/mock/records/other").json() == {"id": "other"}


def test_collection_post_checks_a_model_serializer_that_replaces_the_id_alias():
    class Payload(BaseModel):
        id: int

    class Record(BaseModel):
        id: Annotated[int, FromInput("id")] = Field(serialization_alias="publicId")

        @model_serializer
        def serialize(self) -> dict[str, str]:
            return {"id": f"record-{self.id}"}

    api = SemblanceAPI(stateful=True)

    @api.post("/records")
    def create(payload: Payload) -> Record: ...

    @api.get("/records/{id}")
    def get(id: int) -> Record: ...

    @api.get("/records")
    def ls() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    assert client.post("/records", json={"id": 3}).status_code == 422
    assert client.get("/records").json() == []


def test_stateful_id_registration_and_validation():
    api = SemblanceAPI(stateful=True)

    def no_id() -> Label: ...
    def with_id(order_id: int) -> Order: ...
    def list_out() -> list[Order]: ...
    def empty() -> None: ...

    default = "stateful writes require"
    for decorator, declaration, match in [
        (api.put("/orders"), no_id, default),
        (api.patch("/orders/{order_id}"), lambda: None, "typed path"),
        (api.post("/orders", status_code=204), empty, default),
        (api.put("/orders"), list_out, default),
        (
            api.patch("/orders/{order_id}", response_model=Label),
            with_id,
            "Python field 'order_id'",
        ),
    ]:
        with pytest.raises(TypeError, match=match):
            decorator(declaration)

    @api.post("/orders")
    def collection() -> Label: ...

    api.get("/orders/{order_id:int}")(with_id)
    assert (
        "response model must declare 'order_id'" in api._collection_identity_errors()[0]
    )
    with pytest.raises(ValueError, match="GET /orders/"):
        api.as_fastapi()


def test_legacy_converter_delete_keeps_generated_response():
    api = SemblanceAPI(stateful=True, seed=42)
    api.post("/orders", input=OrderInput, output=Order)(lambda: None)
    api.get("/orders", input=Input, output=list[Order])(lambda: None)
    api.delete("/orders/{order_id:int}", input=Input, output=Order)(lambda: None)

    app = api.as_fastapi()
    client = make_client(app)
    record = {"id": 23, "label": "first"}
    created = client.post("/orders", json={"order_id": 23, "label": "first"})
    assert created.status_code == 200
    assert created.json() == record

    response = client.delete("/orders/23")
    assert response.status_code == 200
    assert set(response.json()) == {"id", "label"}
    assert client.get("/orders").json() == [record]

    responses = app.openapi()["paths"]["/orders/{order_id}"]["delete"]["responses"]
    assert "application/json" in responses["200"]["content"]


def test_legacy_stateful_delete_and_list_response_shapes():
    api = SemblanceAPI(stateful=True)
    api.post("/items", input=Input, output=list[IdResult])(lambda: None)
    api.post("/items/{id}", input=Input, output=IdResult)(lambda: None)
    api.get("/items", input=Input, output=list[IdResult])(lambda: None)
    api.delete("/items/{id}", input=Input, output=IdResult)(lambda: None)
    app = api.as_fastapi()
    client = make_client(app)
    assert client.post("/items", json={}).status_code == 200
    assert client.get("/items").json() == []
    assert client.post("/items/42", json={}).json() == {"id": 42}
    response = client.delete("/items/42")
    assert response.status_code == 204 and response.content == b""
    assert client.get("/items").json() == []
    responses = app.openapi()["paths"]["/items/{id}"]["delete"]["responses"]
    assert "200" not in responses and "content" not in responses["204"]


def test_stateful_rejects_identity_changed_by_output_model_validation():
    class ChangedId(BaseModel):
        id: int

        @field_validator("id")
        @classmethod
        def change_id(cls, value: int) -> int:
            return value + 1

    api = SemblanceAPI(stateful=True)

    @api.put("/records/{id}")
    def put(id: int) -> ChangedId: ...
    @api.get("/records")
    def ls() -> list[ChangedId]: ...

    client = make_client(api.as_fastapi())
    assert client.put("/records/42").status_code == 422
    assert client.get("/records").json() == []


@pytest.mark.parametrize("dependency", [False, True])
def test_embedded_body_alias_is_used_by_runtime_and_openapi(dependency):
    api = SemblanceAPI()

    if dependency:

        def guard(
            payload: Annotated[
                Input | None, Body(embed=True, alias="wire-item")
            ] = None,
        ) -> None:
            if payload is not None and payload.label == "blocked":
                raise HTTPException(403)

        @api.delete("/aliased", status_code=204, dependencies=[Depends(guard)])
        def route() -> None: ...
    else:

        @api.delete("/aliased")
        def route(
            payload: Annotated[Input, Body(embed=True, alias="wire-item")],
        ) -> Label: ...

    app = api.as_fastapi()
    client = make_client(app)
    document = app.openapi()
    request_body = document["paths"]["/aliased"]["delete"]["requestBody"]
    ref = request_body["content"]["application/json"]["schema"]["$ref"]
    envelope = document["components"]["schemas"][ref.split("/")[-1]]

    assert set(envelope["properties"]) == {"wire-item"}
    assert envelope.get("required", []) == ([] if dependency else ["wire-item"])
    assert request_body.get("required", False) is (not dependency)
    if dependency:
        assert client.delete("/aliased").status_code == 204
        assert (
            client.request(
                "DELETE", "/aliased", json={"wire-item": {"label": "blocked"}}
            ).status_code
            == 403
        )
    else:
        assert client.request(
            "DELETE", "/aliased", json={"wire-item": {"label": "sent"}}
        ).json() == {"label": "sent"}
        assert (
            client.request(
                "DELETE", "/aliased", json={"payload": {"label": "sent"}}
            ).status_code
            == 422
        )


def test_collection_post_uses_item_get_path_metadata_supplied_as_a_default():
    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.get("/orders/{order_id:int}")
    def read(order_id: int = Path(gt=10)) -> Order: ...

    @api.get("/orders")
    def collection() -> list[Order]: ...

    client = make_client(api.as_fastapi())
    rejected = client.post("/orders", json={"order_id": 4, "label": "unreadable"})
    assert rejected.status_code == 422
    assert client.get("/orders").json() == []
    accepted = client.post("/orders", json={"order_id": 42, "label": "readable"})
    assert accepted.status_code == 201
    assert client.get("/orders/42").json() == accepted.json()


def test_collection_post_uses_explicit_get_model_path_validator():
    class ReaderInput(BaseModel):
        order_id: int = Field(2, alias="order")
        view: str

        @field_validator("order_id")
        @classmethod
        def require_even_id(cls, value: int) -> int:
            if value % 2:
                raise ValueError("even order ID required")
            return value

    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.get("/orders/{order_id:int}", input=ReaderInput, output=Order)
    def read(): ...

    @api.get("/orders")
    def collection() -> list[Order]: ...

    client = make_client(api.as_fastapi())
    assert client.get("/orders/3?view=summary").status_code == 422
    rejected = client.post("/orders", json={"order_id": 3, "label": "unreadable"})
    assert rejected.status_code == 422
    assert client.get("/orders").json() == []
    accepted = client.post("/orders", json={"order_id": 42, "label": "readable"})
    assert accepted.status_code == 201
    assert client.get("/orders/42?view=summary").json() == accepted.json()


def test_collection_post_defers_get_default_that_depends_on_query_input():
    class ReaderInput(BaseModel):
        order_id: int = 2
        tenant: str
        display: str = Field(default_factory=lambda data: data["tenant"].upper())

        @field_validator("order_id")
        @classmethod
        def require_even_id(cls, value: int) -> int:
            if value % 2:
                raise ValueError("even order ID required")
            return value

    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.get("/orders/{order_id:int}", input=ReaderInput, output=Order)
    def read(): ...

    client = make_client(api.as_fastapi())
    rejected = client.post("/orders", json={"order_id": 3, "label": "odd"})
    assert rejected.status_code == 422
    accepted = client.post("/orders", json={"order_id": 42, "label": "readable"})
    assert accepted.status_code == 201
    assert client.get("/orders/42?tenant=demo&display=DEMO").json() == accepted.json()


def test_writes_defer_get_validators_that_need_query_inputs():
    defaults = []

    def next_serial():
        defaults.append("created")
        return len(defaults)

    class ReaderInput(BaseModel):
        tenant: str
        order_id: int = Field(2, gt=0)
        limit: int = 10
        serial: int = Field(default_factory=next_serial)

        @field_validator("order_id")
        @classmethod
        def check_tenant(cls, value, info):
            if info.data["tenant"] != "demo":
                raise ValueError("unknown tenant")
            return value

        @model_validator(mode="after")
        def check_limit(self):
            if self.order_id > self.limit:
                raise ValueError("ID above limit")
            return self

    api = SemblanceAPI(stateful=True)

    @api.post("/orders", status_code=201)
    def create(payload: OrderInput) -> Order: ...

    @api.put("/orders/{order_id:int}")
    def put(order_id: int, payload: Input) -> Order: ...

    @api.get("/orders/{order_id:int}", input=ReaderInput, output=Order)
    def read(): ...

    client = make_client(api.as_fastapi())
    invalid = client.post("/orders", json={"order_id": 0, "label": "invalid"})
    assert invalid.status_code == 422
    assert "Generated ID" in invalid.json()["detail"]
    created = client.post("/orders", json={"order_id": 42, "label": "created"})
    updated = client.put("/orders/42", json={"label": "updated"})
    assert created.status_code == 201
    assert updated.status_code == 200
    assert defaults == []
    assert client.get("/orders/42?tenant=demo").status_code == 422
    assert client.get("/orders/42?tenant=other&limit=50").status_code == 422
    assert client.get("/orders/42?tenant=demo&limit=50").json() == updated.json()
    assert defaults


def test_inferred_request_binding_matches_native_fastapi():
    details = FastAPI()
    simulator = SemblanceAPI()

    @details.post("/items/{id:int}", response_model=Label, status_code=201)
    def native(
        id: Annotated[int, Path(gt=0)],
        notify: Annotated[bool, Query(alias="send-notice")],
        item: Annotated[Input, Body(embed=True)],
    ):
        return Label(label=item.label)

    @simulator.post("/items/{id:int}", status_code=201)
    def simulated(
        id: Annotated[int, Path(gt=0)],
        notify: Annotated[bool, Query(alias="send-notice")],
        item: Annotated[Input, Body(embed=True)],
    ) -> Label:
        raise AssertionError("declaration called")

    generated = simulator.as_fastapi()
    native_contract, simulated_contract = (
        app.openapi()["paths"]["/items/{id}"]["post"] for app in (details, generated)
    )
    assert native_contract["parameters"] == simulated_contract["parameters"]
    assert (
        native_contract["requestBody"]["required"]
        == simulated_contract["requestBody"]["required"]
    )
    native_client, simulated_client = map(make_client, (details, generated))
    for path, payload, expected in (
        ("/items/42?send-notice=true", {"item": {"label": "sent"}}, 201),
        ("/items/0?send-notice=true", {"item": {"label": "sent"}}, 422),
        ("/items/42?send-notice=bad", {"item": {"label": "sent"}}, 422),
        ("/items/42?send-notice=true", {"label": "sent"}, 422),
    ):
        native_response = native_client.post(path, json=payload)
        simulated_response = simulated_client.post(path, json=payload)
        assert native_response.status_code == simulated_response.status_code == expected
        assert native_response.json() == simulated_response.json()

"""OAuth guards and shared policy dependencies on generated and native routes."""

import base64
from copy import deepcopy
from hashlib import sha256
from inspect import signature
from typing import Annotated
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Path,
    Request,
    Security,
)
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, BeforeValidator, Field, Json, field_serializer

from semblance import ComputedFrom, FromInput, SemblanceAPI
from semblance._execution import Simulation
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import OAuthPaths, create_oauth_router
from semblance.security import (
    CredentialEvidence,
    CredentialScheme,
    FixtureCredential,
    Principal,
    ResponseProjection,
    SecurityError,
    SecurityPolicy,
    SecurityProfile,
    SecurityRuntime,
    oauth_verifier,
    require_oauth,
)
from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    project_resource,
)
from semblance.security_controls import (
    ControlDeniedError,
    Controls,
    Cors,
    Quota,
    RequestLimits,
)
from semblance.testing import test_client as make_client


def _issuer(clock=lambda: 0.0):
    return OAuthEngine(
        (
            ClientRegistration("reader", "fixture", scopes=("read", "status")),
            ClientRegistration(
                "browser",
                redirect_uris=("http://testserver/callback",),
                scopes=("read", "status"),
            ),
        ),
        OAuthPolicy(60, 60, 60, 0),
        clock=clock,
    )


def _token(client, url, scopes):
    response = client.post(
        url,
        data={"grant_type": "client_credentials", "scope": scopes},
        auth=("reader", "fixture"),
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


class Order(BaseModel):
    order_id: Annotated[int, FromInput("order_id")]
    detail: str


def test_oauth_dependency_mount_urls_and_native_principal():
    now = [0.0]
    issuer = _issuer(lambda: now[0])
    router = create_oauth_router(
        issuer,
        prefix="/auth",
        paths=OAuthPaths(token="/token"),
        include_authorize=False,
    )
    access = require_oauth(router)
    api = SemblanceAPI()

    @api.get(
        "/orders/{order_id}/status", dependencies=[Security(access, scopes=["read"])]
    )
    def order_status(order_id: Annotated[int, Path(gt=0)]) -> Order:
        raise AssertionError("declaration called")

    app = api.as_fastapi()
    app.include_router(router)
    assert str(app.url_path_for("openapi")) == "/openapi.json"

    @app.get("/me")
    def me(principal: Annotated[Principal, Depends(access)]):
        return {"subject": principal.subject, "kind": principal.kind}

    def flow(document):
        return next(iter(document["components"]["securitySchemes"].values()))["flows"]

    baseline = deepcopy(app.openapi())
    assert flow(baseline) == {
        "clientCredentials": {
            "tokenUrl": "/auth/token",
            "scopes": {"read": "read", "status": "status"},
        }
    }

    parent = FastAPI()
    parent.mount("/simulation", app)
    parent.mount("/other", app)
    child = api.mount_into(parent, "/child")
    child.include_router(router)
    client = make_client(parent)
    for mount in ("/simulation", "/other", "/child"):
        document = client.get(mount + "/openapi.json").json()
        assert document["servers"][0]["url"] == mount
        advertised = flow(document)["clientCredentials"]["tokenUrl"]
        assert advertised == mount + "/auth/token"
        token = _token(client, advertised, "read")
        assert (
            client.get(
                mount + "/orders/0042/status",
                headers={"Authorization": f"Bearer {token}"},
            ).json()["order_id"]
            == 42
        )
    assert app.openapi() == app.openapi_schema == baseline
    api_path = "/simulation/orders/42/status"
    missing = client.get(api_path)
    assert (
        missing.status_code == 401 and missing.headers["WWW-Authenticate"] == "Bearer"
    )
    assert (
        client.get(api_path, headers={"Authorization": "Bearer missing"}).status_code
        == 401
    )
    wrong = _token(client, "/simulation/auth/token", "status")
    assert (
        client.get(api_path, headers={"Authorization": f"Bearer {wrong}"}).status_code
        == 403
    )
    token = _token(client, "/simulation/auth/token", "read")
    assert client.get(
        "/simulation/me", headers={"Authorization": f"Bearer {token}"}
    ).json() == {"subject": "reader", "kind": "service"}
    revoked = client.post(
        "/simulation/auth/oauth/revoke",
        auth=("reader", "fixture"),
        data={"token": token},
    )
    assert revoked.status_code == 200, revoked.text
    assert (
        client.get(api_path, headers={"Authorization": f"Bearer {token}"}).status_code
        == 401
    )
    expiring = _token(client, "/simulation/auth/token", "read")
    now[0] += 61
    assert (
        client.get(
            api_path, headers={"Authorization": f"Bearer {expiring}"}
        ).status_code
        == 401
    )


def test_oauth_pkce_flow_uses_advertised_endpoints():
    router = create_oauth_router(_issuer())
    guard = require_oauth(router)
    api = SemblanceAPI()

    @api.get("/orders", dependencies=[Security(guard, scopes=["read"])])
    def orders() -> list[Order]: ...

    child = api.as_fastapi()
    child.include_router(router)
    parent = FastAPI()
    parent.mount("/simulation", child)
    client = make_client(parent, follow_redirects=False)
    schema = client.get("/simulation/openapi.json").json()
    flow = next(iter(schema["components"]["securitySchemes"].values()))["flows"][
        "authorizationCode"
    ]
    verifier = "verifier" * 8
    challenge = (
        base64.urlsafe_b64encode(sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    authorization = client.get(
        flow["authorizationUrl"],
        params={
            "response_type": "code",
            "redirect_uri": "http://testserver/callback",
            "client_id": "browser",
            "scope": "read",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "fixture",
        },
    )
    assert authorization.status_code == 302
    code = parse_qs(urlsplit(authorization.headers["location"]).query)["code"][0]
    token = client.post(
        flow["tokenUrl"],
        data={
            "grant_type": "authorization_code",
            "client_id": "browser",
            "code": code,
            "redirect_uri": "http://testserver/callback",
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text
    assert (
        client.get(
            "/simulation/orders",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        ).status_code
        == 200
    )


class PublicOrder(BaseModel):
    order_id: int


def _oauth_profile(issuer, operation, events, *, controls=None):
    return SecurityProfile(
        principals={"reader": Principal("reader", kind="service")},
        schemes={
            "oauth": CredentialScheme(
                "oauth",
                verifier=oauth_verifier(issuer),
                openapi={
                    "type": "oauth2",
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": "/oauth/token",
                            "scopes": {"read": "read", "status": "status"},
                        }
                    },
                },
            ),
        },
        operations={
            operation: SecurityPolicy(
                requirements=(("oauth",),),
                scopes=frozenset({"read"}),
                resource_check=lambda _context, row: row.order_id == 42,
                response_projections=(ResponseProjection(PublicOrder),),
            ),
        },
        controls=controls,
        audit=events.append,
    )


def _native_errors(app):
    @app.exception_handler(SecurityError)
    async def security_error(request, exc):
        return JSONResponse(
            {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
        )


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("parameter", [False, True])
def test_added_policy_scopes_precede_audit_and_project(native, parameter):
    issuer = _issuer()
    route_path = "/orders/{order_id:int}"
    operation = f"GET {route_path}"
    events = []
    profile = _oauth_profile(
        issuer, operation, events, controls=Controls(quotas=(Quota(4, window=60),))
    )
    dependency = profile.require(operation)
    metadata = Security(dependency, scopes=["status"])
    declarations = [] if parameter else [metadata]
    ran = []
    if native:
        app = FastAPI()
        app.state.security_runtime = runtime = SecurityRuntime(profile)
        _native_errors(app)
        router = APIRouter(route_class=SecurityRoute)

        def serve(request, order_id):
            ran.append(order_id)
            order = Order(order_id=order_id, detail="private")
            authorize_resource(request, order)
            return project_resource(request, order.model_dump())

        if parameter:

            @router.get(route_path, response_model=PublicOrder)
            def reader(
                request: Request,
                order_id: int,
                principal: Annotated[Principal, metadata],
            ):
                assert principal.subject == "reader"
                return serve(request, order_id)
        else:

            @router.get(
                route_path, response_model=PublicOrder, dependencies=declarations
            )
            def reader(request: Request, order_id: int):
                return serve(request, order_id)

        app.include_router(router)
        runtime.openapi_security(app)
    else:
        api = SemblanceAPI(security_profile=profile)
        if parameter:

            @api.get(route_path)
            def reader(
                order_id: int, principal: Annotated[Principal, metadata]
            ) -> Order:
                raise AssertionError("declaration called")
        else:

            @api.get(route_path, dependencies=declarations)
            def reader(order_id: int) -> Order:
                raise AssertionError("declaration called")

        app = api.as_fastapi()

    app.include_router(create_oauth_router(issuer))
    client = make_client(app)
    short = _token(client, "/oauth/token", "read")
    events.clear()
    headers = {"Authorization": f"Bearer {short}"}
    app.dependency_overrides[dependency] = lambda: Principal("reader", kind="service")
    assert client.get("/orders/42", headers=headers).status_code == 403
    assert [(event.result, event.reason) for event in events] == [
        ("deny", "missing_operation_grant")
    ]
    assert ran == []
    app.dependency_overrides.clear()
    token = _token(client, "/oauth/token", "read status")
    headers = {"Authorization": f"Bearer {token}"}
    events.clear()
    success = client.get("/orders/42", headers=headers)
    assert success.status_code == 200 and success.json() == {"order_id": 42}
    assert sum(event.reason == "operation_allowed" for event in events) == 1
    assert client.get("/orders/43", headers=headers).status_code == 403
    doc = app.openapi()["paths"]["/orders/{order_id}"]["get"]
    assert doc["security"] == [{"oauth": ["read", "status"]}]
    assert doc["x-semblance-security"]["scopes"] == ["read", "status"]


def test_native_policy_requires_matched_runtime_and_resource_context():
    operation = "GET /orders"
    issuer = _issuer()
    profile = _oauth_profile(issuer, operation, [])
    called = []
    dependency = profile.require(operation)
    for route_class, runtime, expected, hits in [
        (SecurityRoute, None, 500, []),
        (
            SecurityRoute,
            SecurityRuntime(_oauth_profile(issuer, operation, [])),
            500,
            [],
        ),
        (None, SecurityRuntime(profile), 500, []),
        (SecurityRoute, SecurityRuntime(profile), 403, ["ran"]),
    ]:
        called.clear()
        app = FastAPI()
        _native_errors(app)
        if runtime is not None:
            app.state.security_runtime = runtime
        router = (
            APIRouter(route_class=route_class)
            if route_class is not None
            else APIRouter()
        )

        @router.get("/orders", dependencies=[Depends(dependency)])
        def orders():
            called.append("ran")
            return {"private": "never sent"}

        app.include_router(router)
        app.include_router(create_oauth_router(issuer))
        client = make_client(app)
        token = _token(client, "/oauth/token", "read")
        response = client.get("/orders", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == expected and set(response.json()) == {"detail"}
        assert called == hits


@pytest.mark.parametrize("profile", [None, SecurityProfile()], ids=["none", "empty"])
def test_required_fastapi_guards_without_operation_policy(profile):
    api = SemblanceAPI(security_profile=profile)
    first = APIKeyHeader(name="X-First", scheme_name="first")
    second = APIKeyHeader(name="X-Second", scheme_name="second")
    optional = APIKeyHeader(name="X-Optional", scheme_name="optional", auto_error=False)

    @api.get("/orders/{order_id:int}", dependencies=[Depends(first), Depends(second)])
    def orders(order_id: int) -> Order: ...

    @api.get(
        "/mixed/{order_id}",
        dependencies=[Depends(first), Depends(second), Depends(optional)],
    )
    def mixed(order_id: int) -> Order: ...

    @api.get("/optional/{order_id}", dependencies=[Depends(optional)])
    def optional_guard(order_id: int) -> Order: ...

    app = api.as_fastapi()
    client = make_client(app)
    for path in ("/orders/1", "/mixed/1"):
        for headers in ({"X-First": "first"}, {"X-Second": "second"}):
            assert client.get(path, headers=headers).status_code in {401, 403}
        assert (
            client.get(
                path, headers={"X-First": "first", "X-Second": "second"}
            ).status_code
            == 200
        )
    assert client.get("/optional/1").status_code == 200

    for _ in range(2):
        schema = app.openapi()
        paths = schema["paths"]
        assert paths["/orders/{order_id}"]["get"]["security"] == [
            {"first": [], "second": []}
        ]
        assert paths["/mixed/{order_id}"]["get"]["security"] == [
            {"first": [], "second": []},
            {"first": [], "second": [], "optional": []},
        ]
        assert paths["/optional/{order_id}"]["get"]["security"] == [
            {},
            {"optional": []},
        ]
        assert set(schema["components"]["securitySchemes"]) == {
            "first",
            "second",
            "optional",
        }


@pytest.mark.parametrize("require_extra_header", [False, True])
def test_nested_fastapi_guards_preserve_credential_alternatives(require_extra_header):
    first = APIKeyHeader(name="X-First", scheme_name="first", auto_error=False)
    second = APIKeyHeader(name="X-Second", scheme_name="second", auto_error=False)
    extra = APIKeyHeader(name="X-Extra", scheme_name="extra")
    optional = APIKeyHeader(name="X-Optional", scheme_name="optional", auto_error=False)

    def require_either(
        left: Annotated[str | None, Depends(first)],
        right: Annotated[str | None, Depends(second)],
    ) -> None:
        if left is None and right is None:
            raise HTTPException(401)

    api = SemblanceAPI()
    dependencies = [Depends(require_either), Depends(optional)]
    if require_extra_header:
        dependencies.append(Depends(extra))

    @api.get("/orders/{order_id}", dependencies=dependencies)
    def orders(order_id: int) -> Order: ...

    app = api.as_fastapi()
    client = make_client(app)
    headers = {"X-Extra": "extra"} if require_extra_header else {}
    assert client.get("/orders/1", headers=headers).status_code == 401
    assert (
        client.get("/orders/1", headers={**headers, "X-Optional": "opt-in"}).status_code
        == 401
    )
    for name in ("X-First", "X-Second"):
        assert (
            client.get("/orders/1", headers={**headers, name: "key"}).status_code == 200
        )

    required = {"extra": []} if require_extra_header else {}
    for _ in range(2):
        operation = app.openapi()["paths"]["/orders/{order_id}"]["get"]
        assert operation["security"] == [
            {"first": [], **required},
            {"second": [], **required},
            {"first": [], "optional": [], **required},
            {"second": [], "optional": [], **required},
        ]


@pytest.mark.parametrize("embedded", [False, True])
def test_dependency_body_supplied_fields_follow_write_policy(embedded, monkeypatch):
    class Update(BaseModel):
        color: str = Field("blue", alias="displayColor")

    class Result(BaseModel):
        id: int

    policy = SecurityPolicy(
        requirements=(("key",),), write_roles={"color": frozenset({"editor"})}
    )
    profile = SecurityProfile(
        principals={
            "viewer": Principal("viewer"),
            "editor": Principal("editor", roles=frozenset({"editor"})),
        },
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Key",
                credentials=(
                    FixtureCredential("view", "viewer", "viewer-key"),
                    FixtureCredential("edit", "editor", "editor-key"),
                ),
            )
        },
        operations={"POST /direct": policy, "POST /dependency": policy},
    )
    api = SemblanceAPI(stateful=True, security_profile=profile)
    body_input = Annotated[
        Update | None, Body(embed=embedded, alias="update" if embedded else None)
    ]
    calls = []

    def bind(payload: body_input = None) -> None:
        calls.append("bind")

    def nested(_: Annotated[None, Depends(bind)]) -> None:
        pass

    @api.post("/direct")
    def direct(payload: body_input = None) -> Result: ...

    @api.post("/dependency", dependencies=[Depends(nested), Depends(bind)])
    def dependency() -> Result: ...

    @api.get("/dependency")
    def records() -> list[Result]: ...

    generated = []
    generate = Simulation.generate

    def track_generation(self, spec, request, merged, seed):
        if spec.path == "/dependency":
            assert "color" not in type(merged).model_fields
        generated.append(spec.path)
        return generate(self, spec, request, merged, seed)

    monkeypatch.setattr(Simulation, "generate", track_generation)
    app = api.as_fastapi()
    client = make_client(app)
    viewer = {"X-Key": "viewer-key"}
    editor = {"X-Key": "editor-key"}
    supplied = {"displayColor": "blue"}
    body = {"update": supplied} if embedded else supplied
    for path in ("/direct", "/dependency"):
        assert client.post(path, headers=viewer, json=body).status_code == 403
    assert generated == []
    assert client.get("/dependency").json() == []
    assert calls == ["bind"]

    for path in ("/direct", "/dependency"):
        empty = {"update": {}} if embedded else {}
        assert client.post(path, headers=viewer, json=empty).status_code == 200
        assert client.post(path, headers=viewer).status_code == 200
        assert client.post(path, headers=editor, json=body).status_code == 200

    async def override(payload: body_input = None):
        calls.append("override")
        try:
            yield
        finally:
            calls.append("cleanup")

    app.dependency_overrides[bind] = override
    calls.clear()
    assert client.post("/dependency", headers=viewer, json=body).status_code == 403
    assert calls == ["override", "cleanup"]

    app.dependency_overrides[bind] = lambda: None
    assert client.post("/dependency", headers=viewer, json=body).status_code == 200

    def with_default(payload: body_input = Update(displayColor="blue")) -> None:
        pass

    app.dependency_overrides[bind] = with_default
    assert (
        client.post(
            "/dependency", headers=viewer, json={} if embedded else None
        ).status_code
        == 200
    )
    assert client.post("/dependency", headers=viewer, json=body).status_code == 403


@pytest.mark.skipif(
    "scope" not in signature(Depends).parameters,
    reason="FastAPI lacks dependency scopes",
)
def test_dependency_body_preserves_function_scoped_override():
    class Update(BaseModel):
        color: str = "blue"

    class Result(BaseModel):
        id: int

    api = SemblanceAPI(
        security_profile=SecurityProfile(
            default=SecurityPolicy(
                requirements=((),), write_roles={"color": frozenset({"editor"})}
            ),
        )
    )
    events = []

    def bind(payload: Update) -> None:
        pytest.fail("FastAPI must use the override")

    def resource():
        events.append("enter resource")
        try:
            yield
        finally:
            events.append("exit resource")

    def override(
        payload: Update, _: Annotated[None, Depends(resource, scope="function")]
    ):
        events.append("enter override")
        try:
            yield
        finally:
            events.append("exit override")

    @api.post("/records", dependencies=[Depends(bind, scope="function")])
    def records() -> Result: ...

    app = api.as_fastapi()
    app.dependency_overrides[bind] = override
    client = make_client(app)
    assert client.post("/records", json={}).status_code == 200
    assert events == [
        "enter resource",
        "enter override",
        "exit override",
        "exit resource",
    ]
    assert client.post("/records", json={"color": "blue"}).status_code == 403


@pytest.mark.parametrize(
    "case",
    ["null", "embedded-null", "embedded-validation-alias", "raw-json", "raw-null"],
)
def test_dependency_body_policies_follow_fastapi_validation(case):
    class Update(BaseModel):
        color: str | None = "blue"

    class Result(BaseModel):
        id: int

    def clear_color(value):
        return {"color": None} if value is None else value

    async def read_json(request: Request) -> None:
        assert await request.json() is None

    dependencies = []
    media_type = "application/json"
    if case == "raw-json":
        media_type = "text/plain"
        body_input = Annotated[Json[Update], Body(media_type=media_type)]
        content = '{"color":"blue"}'
    elif case == "raw-null":
        media_type = "text/plain"
        body_input = Annotated[
            Json[Annotated[Update, BeforeValidator(clear_color)]],
            Body(media_type=media_type),
        ]
        dependencies = [Depends(read_json)]
        content = "null"
    elif case == "embedded-validation-alias":
        body_input = Annotated[
            Update, Body(embed=True, alias="update", validation_alias="wire")
        ]
        content = '{"wire":{"color":"blue"}}'
    elif case == "embedded-null":
        body_input = Annotated[
            Update, BeforeValidator(clear_color), Body(embed=True, alias="update")
        ]
        content = '{"update":null}'
    else:
        body_input = Annotated[Update, BeforeValidator(clear_color), Body()]
        content = "null"

    api = SemblanceAPI(
        security_profile=SecurityProfile(
            default=SecurityPolicy(
                requirements=((),), write_roles={"color": frozenset({"editor"})}
            )
        )
    )

    def bind(payload: body_input) -> None:
        pass

    @api.post("/direct", dependencies=dependencies)
    def direct(payload: body_input) -> Result: ...

    @api.post("/dependency", dependencies=[*dependencies, Depends(bind)])
    def dependency() -> Result: ...

    client = make_client(api.as_fastapi())
    request = {"content": content, "headers": {"Content-Type": media_type}}
    direct_status = client.post("/direct", **request).status_code
    # FastAPI 0.115 reports null and an unrecognized envelope key as missing.
    assert direct_status in ({403} if media_type == "text/plain" else {403, 422})
    assert client.post("/dependency", **request).status_code == direct_status


def test_combined_guard_requirements_and_invalid_policy_registration():
    operation = "GET /orders"

    def custom(request, runtime):
        if request.headers.get("X-Custom") == "fixture":
            return CredentialEvidence("reader", "custom-proof")
        return None

    profile = SecurityProfile(
        principals={"reader": Principal("reader")},
        schemes={
            "bearer": CredentialScheme(
                "bearer",
                credentials=(FixtureCredential("b", "reader", "fixture-bearer"),),
            ),
            "session": CredentialScheme(
                "cookie",
                name="session",
                credentials=(FixtureCredential("c", "reader", "fixture-session"),),
            ),
            "custom": CredentialScheme("custom", verifier=custom),
        },
        operations={
            operation: SecurityPolicy(
                requirements=(("bearer",), ("session",), ("custom",))
            )
        },
    )
    requires_key = APIKeyHeader(name="X-Guard")
    selector = profile.require(operation)
    api = SemblanceAPI(security_profile=profile)
    with pytest.raises(TypeError, match="matching operation"):
        api.get("/bad", dependencies=[Depends(selector)])(lambda: None)
    with pytest.raises(TypeError, match="every credential alternative"):
        api.get("/orders", dependencies=[Security(selector, scopes=["read"])])(
            lambda: None
        )
    with pytest.raises(TypeError, match="one Semblance"):
        api.get("/orders", dependencies=[Depends(selector), Depends(selector)])(
            lambda: None
        )

    @api.get("/orders", dependencies=[Depends(selector), Depends(requires_key)])
    def orders() -> list[Order]: ...

    app = api.as_fastapi()
    client = make_client(app)
    for evidence in (
        {"Authorization": "Bearer fixture-bearer"},
        {"Cookie": "session=fixture-session"},
        {"X-Custom": "fixture"},
    ):
        assert client.get("/orders", headers=evidence).status_code in {401, 403}
        assert (
            client.get("/orders", headers={**evidence, "X-Guard": "local"}).status_code
            == 200
        )
    assert client.get("/orders", headers={"X-Guard": "local"}).status_code == 401
    op = app.openapi()["paths"]["/orders"]["get"]
    assert op["security"] == [
        {"bearer": [], "APIKeyHeader": []},
        {"session": [], "APIKeyHeader": []},
    ]
    assert op["x-semblance-security"]["requiredGuards"] == {"APIKeyHeader": []}
    assert op["x-semblance-security"]["unrepresentableAlternatives"] == [["custom"]]


def test_native_policy_controls_reject_stream_before_handler():
    path = "/orders"
    events = []
    ran = []
    profile = SecurityProfile(
        operations={f"POST {path}": SecurityPolicy(requirements=((),))},
        controls=Controls(
            limits=RequestLimits(body_bytes=16),
            cors=Cors(origins=("https://client.example",), methods=("POST",)),
        ),
        audit=events.append,
    )
    app = FastAPI()
    app.state.security_runtime = runtime = SecurityRuntime(profile)
    _native_errors(app)
    router = APIRouter(route_class=SecurityRoute)

    @router.post(path, dependencies=[Depends(profile.require(f"POST {path}"))])
    def orders(request: Request):
        ran.append(request)
        return {}

    def format_error(request: Request, error: ControlDeniedError) -> JSONResponse:
        request_id = uuid4().hex
        runtime.control_error(request, error, request_id)
        failure = SecurityError(error.status, error.reason)
        return JSONResponse(
            {"detail": failure.detail},
            status_code=failure.status_code,
            headers={**failure.headers, "X-Request-ID": request_id},
        )

    app.include_router(router)
    assert runtime.controls is not None
    runtime.controls.wrap(app, formatter=format_error)
    client = make_client(app)
    cors = client.options(
        path,
        headers={
            "Origin": "https://client.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert cors.headers["Access-Control-Allow-Origin"] == "https://client.example"
    response = client.post(path, content=iter([b"12345678", b"12345678", b"9"]))
    assert response.status_code == 413
    assert ran == []
    assert len(events) == 1 and events[0].request_id == response.headers["X-Request-ID"]


def _private_field(label: str) -> str:
    return "changed" if label == "15" else "stable"


@pytest.mark.parametrize("expose_id", [False, True])
def test_collection_post_checks_id_in_the_selected_projection(expose_id):
    class Input(BaseModel):
        id: int
        label: str = "record"

    class Record(BaseModel):
        id: Annotated[int, FromInput("id")]
        label: Annotated[str, FromInput("label")]

    class Hidden(BaseModel):
        label: str

    class Exposed(Hidden):
        public_id: int = Field(validation_alias="id", serialization_alias="publicId")

        @field_serializer("public_id")
        def serialize_id(self, value: int) -> str:
            return f"record-{value}"

    profile = SecurityProfile(
        principals={"writer": Principal("writer")},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Key",
                credentials=(FixtureCredential("fixture", "writer", "sandbox"),),
            )
        },
        operations={
            "POST /records": SecurityPolicy(
                requirements=(("key",),),
                response_projections=(
                    ResponseProjection(Exposed if expose_id else Hidden),
                ),
            )
        },
    )
    api = SemblanceAPI(stateful=True, security_profile=profile)

    @api.post("/records", dependencies=[Depends(profile.require("POST /records"))])
    def create(payload: Input) -> Record: ...

    @api.get("/records/{id}")
    def get(id: int) -> Record: ...

    @api.get("/records")
    def ls() -> list[Record]: ...

    client = make_client(api.as_fastapi())
    response = client.post("/records", json={"id": 3}, headers={"X-Key": "sandbox"})
    if expose_id:
        assert response.status_code == 422
        assert client.get("/records").json() == []
    else:
        assert response.status_code == 200
        assert response.json() == {"label": "record"}
        assert client.get("/records/3").json() == {"id": 3, "label": "record"}


def test_inferred_write_policy_tracks_supplied_aliases_and_preserves_records_on_projection_failure():
    class Model(BaseModel):
        id: int
        label: Annotated[str, FromInput("label")]
        secret: Annotated[str, ComputedFrom(("label",), _private_field)]

    class WriteBody(BaseModel):
        label: str
        secret: str = Field("stable", alias="private")

    class Public(BaseModel):
        id: int
        label: int

    auth = CredentialScheme(
        "api_key",
        name="X-Key",
        credentials=(FixtureCredential("fixture", "writer", "sandbox"),),
    )
    policy = SecurityPolicy(
        requirements=(("key",),),
        write_roles={"secret": frozenset({"admin"})},
        response_projections=(ResponseProjection(Public),),
    )
    path = "/records/{id}"
    profile = SecurityProfile(
        principals={"writer": Principal("writer")},
        schemes={"key": auth},
        operations={f"{method} {path}": policy for method in ("POST", "PUT", "PATCH")},
    )
    api = SemblanceAPI(stateful=True, security_profile=profile)

    @api.post(
        path, status_code=201, dependencies=[Depends(profile.require(f"POST {path}"))]
    )
    def create(id: int, payload: Annotated[WriteBody, Body(embed=True)]) -> Model: ...
    @api.patch(path, dependencies=[Depends(profile.require(f"PATCH {path}"))])
    def patch(id: int, payload: Annotated[WriteBody, Body(embed=True)]) -> Model: ...
    @api.put(path, dependencies=[Depends(profile.require(f"PUT {path}"))])
    def put(id: int, payload: Annotated[WriteBody, Body(embed=True)]) -> Model: ...
    @api.get(path)
    def get(id: int) -> Model: ...
    @api.get("/records")
    def ls() -> list[Model]: ...

    app = api.as_fastapi()
    client = make_client(app)
    headers = {"X-Key": "sandbox"}
    assert (
        client.post(
            "/records/42", headers=headers, json={"payload": {"label": "bad"}}
        ).status_code
        == 500
    )
    assert client.get("/records").json() == []
    created = client.post(
        "/records/42", headers=headers, json={"payload": {"label": "1"}}
    )
    assert created.status_code == 201 and created.json() == {"id": 42, "label": 1}
    assert "201" in app.openapi()["paths"][path]["post"]["responses"]
    assert (
        client.patch(
            "/records/0042", headers=headers, json={"payload": {"label": "2"}}
        ).status_code
        == 200
    )
    for payload, status in [
        ({"label": "3", "private": "stable"}, 403),
        ({"label": "15"}, 403),
        ({"label": "bad"}, 500),
    ]:
        assert (
            client.patch(
                "/records/42", headers=headers, json={"payload": payload}
            ).status_code
            == status
        )
        assert client.get("/records/42").json() == {
            "id": 42,
            "label": "2",
            "secret": "stable",
        }
    assert (
        client.put(
            "/records/42", headers=headers, json={"payload": {"label": "bad"}}
        ).status_code
        == 500
    )
    assert client.get("/records/42").json() == {
        "id": 42,
        "label": "2",
        "secret": "stable",
    }

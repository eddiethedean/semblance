"""Tests for mount_into and middleware."""

from types import SimpleNamespace

from fastapi import Depends, FastAPI

from semblance import ScenarioStep, SecurityProfile, SemblanceAPI
from semblance.testing import test_client as make_client
from tests.example_models import User, UserQuery


def test_mount_into_prefix():
    api = SemblanceAPI()
    api.get("/users", input=UserQuery, output=list[User], list_count=1)(lambda: None)
    parent = FastAPI()
    api.mount_into(parent, "/api")
    client = make_client(parent)
    r = client.get("/api/users?name=alice")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 1
    assert data[0]["name"] == "alice"


def test_mount_into_root():
    api = SemblanceAPI()
    api.get("/items", input=UserQuery, output=list[User], list_count=1)(lambda: None)
    parent = FastAPI()
    api.mount_into(parent, "/")
    client = make_client(parent)
    assert client.get("/items?name=x").status_code == 200


def test_apps_from_one_builder_share_simulation_state_with_local_security(monkeypatch):
    monkeypatch.setattr(
        "semblance.rate_limit.time", SimpleNamespace(monotonic=lambda: 100.0)
    )
    api = SemblanceAPI(stateful=True, security_profile=SecurityProfile())
    api.post("/users", input=UserQuery, output=User)(lambda: None)
    api.get("/users", input=UserQuery, output=list[User])(lambda: None)
    api.get("/limit", input=UserQuery, output=User, rate_limit=1)(lambda: None)
    api.get(
        "/scenario",
        input=UserQuery,
        output=User,
        scenario=[ScenarioStep(status=418), ScenarioStep(status=200)],
    )(lambda: None)

    calls = []

    def guard():
        calls.append("original")

    @api.get("/guard", dependencies=[Depends(guard)])
    def guarded() -> User: ...

    first = api.as_fastapi()
    parent = FastAPI()
    child = api.mount_into(parent, "/sim")
    child.dependency_overrides[guard] = lambda: calls.append("override")

    with make_client(first) as first_client, make_client(parent) as second_client:
        response = first_client.post("/users", json={"name": "alice"})
        assert response.status_code == 200
        assert second_client.get("/sim/users").json() == [response.json()]
        api.clear_store("/users")
        assert first_client.get("/users").json() == []
        assert second_client.get("/sim/users").json() == []
        assert first_client.get("/limit").status_code == 200
        assert second_client.get("/sim/limit").status_code == 429
        assert first_client.get("/scenario").status_code == 418
        assert second_client.get("/sim/scenario").status_code == 200
        assert first_client.get("/guard").status_code == 200
        assert second_client.get("/sim/guard").status_code == 200

    assert calls == ["original", "override"]
    assert first.state.security is not child.state.security


def test_add_middleware_adds_header():
    from starlette.middleware.base import BaseHTTPMiddleware

    class AddHeaderMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers["X-Semblance-Test"] = "ok"
            return response

    api = SemblanceAPI()
    api.get("/users", input=UserQuery, output=list[User], list_count=1)(lambda: None)
    api.add_middleware(AddHeaderMiddleware)
    client = make_client(api.as_fastapi())
    r = client.get("/users?name=x")
    assert r.status_code == 200
    assert r.headers.get("X-Semblance-Test") == "ok"


def test_first_registered_middleware_is_outermost():
    from starlette.middleware.base import BaseHTTPMiddleware

    events = []

    class RecordMiddleware(BaseHTTPMiddleware):
        def __init__(self, app, name):
            super().__init__(app)
            self.name = name

        async def dispatch(self, request, call_next):
            events.append(f"{self.name}:request")
            response = await call_next(request)
            events.append(f"{self.name}:response")
            return response

    api = SemblanceAPI()
    api.get("/users", input=UserQuery, output=User)(lambda: None)
    api.add_middleware(RecordMiddleware, name="first")
    api.add_middleware(RecordMiddleware, name="second")

    with make_client(api.as_fastapi()) as client:
        assert client.get("/users").status_code == 200

    assert events == [
        "first:request",
        "second:request",
        "second:response",
        "first:response",
    ]

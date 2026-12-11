"""Security profile contracts for core routes."""

import asyncio
import json
from pathlib import Path
from sys import maxsize
from typing import Annotated, Literal
from uuid import UUID

import pytest
from fastapi import Depends, Request
from pydantic import BaseModel, Field

from semblance import (
    FromInput,
    FromJsonFixture,
    PageSlice,
    PageTable,
    PaginatedResponse,
    SemblanceAPI,
    factory,
)
from semblance.security import (
    AuditEvent,
    CredentialEvidence,
    CredentialScheme,
    FixtureCredential,
    Principal,
    ResponseProjection,
    SecurityOutcome,
    SecurityPolicy,
    SecurityProfile,
    SecurityRequirement,
    SecurityRuntime,
)
from semblance.security_controls import Controls, Quota
from semblance.testing import test_client as make_client


class Query(BaseModel):
    page_token: str | None = None


class InvoiceInput(BaseModel):
    id: str = ""
    tenant: str
    amount: int
    private_reference: str = "fixture reference"
    internal_status: str = "fixture status"


class Invoice(BaseModel):
    id: Annotated[str, FromInput("id")]
    tenant: Annotated[str, FromInput("tenant")]
    amount: Annotated[int, FromInput("amount")]
    private_reference: Annotated[str, FromInput("private_reference")]
    internal_status: Annotated[str, FromInput("internal_status")] = "fixture status"


class PublicInvoice(BaseModel):
    id: str
    amount: int


def test_bearer_challenges_distinguish_credentials_scopes_and_other_grants() -> None:
    requirements = (("basic",), ("token",))
    profile = SecurityProfile(
        principals={"alice": Principal("alice")},
        schemes={
            "basic": CredentialScheme(
                "basic",
                credentials=(
                    FixtureCredential(
                        "basic", "alice", "basic-secret", username="alice"
                    ),
                ),
            ),
            "token": CredentialScheme(
                "bearer",
                credentials=(
                    FixtureCredential("current", "alice", "current-token"),
                    FixtureCredential(
                        "expired", "alice", "expired-token", expires_at=10
                    ),
                ),
            ),
        },
        operations={
            "GET /scopes": SecurityPolicy(requirements, scopes=frozenset({"read"})),
            "GET /roles": SecurityPolicy(requirements, roles=frozenset({"reader"})),
            "GET /groups": SecurityPolicy(
                requirements, scopes=frozenset({"read"}), groups=frozenset({"staff"})
            ),
        },
        clock=lambda: 10,
    )
    api = SemblanceAPI(security_profile=profile)
    for path in ("/scopes", "/roles", "/groups"):
        api.get(path, input=Query, output=PublicInvoice)(lambda: None)

    challenge = 'Basic realm="semblance", Bearer'
    with make_client(api.as_fastapi()) as client:
        missing = client.get("/scopes")
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == challenge
        invalid_basic = client.get("/scopes", auth=("alice", "wrong-basic"))
        assert invalid_basic.status_code == 401
        assert invalid_basic.headers["www-authenticate"] == challenge

        for token in ("unknown-token", "expired-token"):
            invalid = client.get(
                "/scopes", headers={"Authorization": f"Bearer {token}"}
            )
            assert invalid.status_code == 401
            assert (
                invalid.headers["www-authenticate"]
                == f'{challenge} error="invalid_token"'
            )
            assert token not in invalid.text

        headers = {"Authorization": "Bearer current-token"}
        denied = client.get("/scopes", headers=headers)
        assert denied.status_code == 403
        assert denied.headers["www-authenticate"] == 'Bearer error="insufficient_scope"'
        assert "current-token" not in denied.text
        for response in (
            client.get("/scopes", auth=("alice", "basic-secret")),
            client.get("/roles", headers=headers),
            client.get("/groups", headers=headers),
        ):
            assert response.status_code == 403
            assert "www-authenticate" not in response.headers


def test_verified_bearer_with_missing_companion_gets_a_bare_challenge() -> None:
    profile = SecurityProfile(
        principals={"alice": Principal("alice")},
        schemes={
            "first": CredentialScheme(
                "bearer",
                credentials=(FixtureCredential("first", "alice", "first-token"),),
            ),
            "second": CredentialScheme(
                "bearer",
                credentials=(FixtureCredential("second", "alice", "second-token"),),
            ),
            "key": CredentialScheme(
                "api_key",
                name="X-Fixture-Key",
                credentials=(FixtureCredential("key", "alice", "fixture-key"),),
            ),
        },
        default=SecurityPolicy(requirements=(("first", "key"), ("second",))),
    )
    api = SemblanceAPI(security_profile=profile)
    api.get("/records", input=Query, output=PublicInvoice)(lambda: None)

    with make_client(api.as_fastapi()) as client:
        headers = {"Authorization": "Bearer first-token"}
        missing = client.get("/records", headers=headers)
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"
        assert (
            client.get(
                "/records", headers={**headers, "X-Fixture-Key": "fixture-key"}
            ).status_code
            == 200
        )


@pytest.mark.parametrize(
    ("key", "missing_subjects"),
    [
        ("subject", (None, None)),
        ("tenant", ("alice", "bob")),
        ("credential", (None, None)),
    ],
)
def test_missing_identity_quota_keys_share_only_their_own_bucket(
    key: Literal["subject", "tenant", "credential"],
    missing_subjects: tuple[str | None, str | None],
) -> None:
    def verify(request: Request, runtime: SecurityRuntime) -> CredentialEvidence | None:
        subject = request.headers.get("X-Fixture-Subject")
        if subject is None:
            return None
        return CredentialEvidence(subject, "" if subject == "empty" else subject)

    profile = SecurityProfile(
        principals={
            "alice": Principal("alice"),
            "bob": Principal("bob"),
            "empty": Principal("empty", tenant=""),
            "named": Principal("named", tenant="north"),
        },
        schemes={"fixture": CredentialScheme("custom", verifier=verify)},
        default=SecurityPolicy(requirements=(("fixture",), ())),
        controls=Controls(
            quotas=(
                Quota(1, window=10, key=key, operations=("GET /records",)),
                Quota(1, window=10, key=key, operations=("GET /other",)),
            )
        ),
        clock=lambda: 0.0,
    )
    api = SemblanceAPI(security_profile=profile)
    for path in ("/records", "/other"):
        api.get(path, input=Query, output=PublicInvoice)(lambda: None)

    first_missing, second_missing = (
        {"X-Fixture-Subject": subject} if subject is not None else {}
        for subject in missing_subjects
    )
    populated = {"X-Fixture-Subject": "empty"}

    with (
        make_client(api.as_fastapi()) as client,
        make_client(api.as_fastapi()) as other,
    ):
        assert client.get("/records", headers=first_missing).status_code == 200
        limited = client.get("/records", headers=second_missing)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "10"

        assert client.get("/records", headers=populated).status_code == 200
        assert client.get("/records", headers=populated).status_code == 429
        assert (
            client.get("/records", headers={"X-Fixture-Subject": "named"}).status_code
            == 200
        )
        assert client.get("/other", headers=second_missing).status_code == 200
        assert other.get("/records", headers=second_missing).status_code == 200


@pytest.mark.parametrize(
    ("profile_options", "retained"),
    [({}, 3), ({"audit_history_limit": 0}, 0), ({"audit_history_limit": 2}, 2)],
    ids=("default", "callback-only", "bounded"),
)
def test_audit_history_retention_and_reset(
    profile_options: dict[str, int], retained: int
) -> None:
    delivered: list[AuditEvent] = []
    profile = SecurityProfile(audit=delivered.append, **profile_options)
    api = SemblanceAPI(security_profile=profile)
    api.get("/records", input=Query, output=PublicInvoice)(lambda: None)
    first_app = api.as_fastapi()
    second_app = api.as_fastapi()
    first_runtime = first_app.state.security
    second_runtime = second_app.state.security

    with make_client(first_app) as first, make_client(second_app) as second:
        responses = [first.get("/records") for _ in range(3)]
        assert all(response.status_code == 200 for response in responses)
        assert [event.request_id for event in delivered] == [
            response.headers["X-Request-ID"] for response in responses
        ]
        recorded = first_runtime.audit_events
        assert recorded == tuple(delivered[3 - retained :])
        assert second_runtime.audit_events == ()

        response = second.get("/records")
        assert response.status_code == 200
        assert delivered[3].request_id == response.headers["X-Request-ID"]
        assert first_runtime.audit_events == recorded

        first_runtime.reset()
        assert first_runtime.audit_events == ()
        assert second_runtime.audit_events == ((delivered[3],) if retained else ())
        assert recorded == tuple(delivered[3 - retained : 3])
        assert len(delivered) == 4

        response = first.get("/records")
        assert response.status_code == 200
        assert delivered[4].request_id == response.headers["X-Request-ID"]
        assert first_runtime.audit_events == ((delivered[4],) if retained else ())


@pytest.mark.parametrize("limit", [-1, True, 1.5, maxsize + 1])
def test_audit_history_limit_requires_nonnegative_integer(limit: object) -> None:
    with pytest.raises(ValueError, match="audit_history_limit"):
        SecurityProfile(audit_history_limit=limit)


def test_policy_uses_declared_template_for_path_converters() -> None:
    profile = SecurityProfile(
        operations={"GET /orders/{id:int}": SecurityPolicy()},
    )
    api = SemblanceAPI(security_profile=profile)
    api.get("/orders/{id:int}", input=Query, output=PublicInvoice)(lambda: None)
    app = api.as_fastapi()
    with make_client(app) as client:
        assert client.get("/orders/12").status_code == 401
        operation = app.openapi()["paths"]["/orders/{id}"]["get"]
        assert "security" not in operation
        assert operation["x-semblance-security"]["denyAll"] is True
        assert operation["x-semblance-security"]["alternatives"] == []
        assert "denies all requests" in operation["description"]


def test_openapi_security_preserves_complete_credential_alternatives() -> None:
    def verify(request: Request, runtime: SecurityRuntime) -> CredentialEvidence | None:
        if request.headers.get("X-Test-Custom") == "fixture-custom":
            return CredentialEvidence("alice", "custom-alice")
        return None

    profile = SecurityProfile(
        principals={"alice": Principal("alice")},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Test-Key",
                credentials=(FixtureCredential("key-alice", "alice", "fixture-key"),),
            ),
            "partner": CredentialScheme(
                "api_key",
                name="X-Test-Partner",
                credentials=(
                    FixtureCredential("partner-alice", "alice", "fixture-partner"),
                ),
            ),
            "custom": CredentialScheme("custom", verifier=verify),
        },
        operations={
            "GET /anonymous": SecurityPolicy(requirements=((),)),
            "GET /key": SecurityPolicy(requirements=(("key",),)),
            "GET /custom": SecurityPolicy(requirements=(("custom",),)),
            "GET /mixed": SecurityPolicy(
                requirements=(("key", "partner"), ("custom", "partner")),
            ),
        },
    )
    api = SemblanceAPI(security_profile=profile)
    description = "Returns invoices."
    for path in ("/anonymous", "/key", "/custom", "/mixed", "/inherited"):
        api.get(path, input=Query, output=PublicInvoice, description=description)(
            lambda: None
        )
    app = api.as_fastapi()
    app.openapi()["security"] = [{"key": []}]

    key = {"X-Test-Key": "fixture-key"}
    partner = {"X-Test-Partner": "fixture-partner"}
    custom = {"X-Test-Custom": "fixture-custom"}
    with make_client(app) as client:
        schema = client.get("/openapi.json").json()
        assert schema["security"] == [{"key": []}]
        operations = {path: item["get"] for path, item in schema["paths"].items()}
        assert operations["/anonymous"]["security"] == [{}]
        assert operations["/key"]["security"] == [{"key": []}]
        assert "security" not in operations["/inherited"]
        assert "x-semblance-security" not in operations["/inherited"]
        assert "security" not in operations["/custom"]
        assert operations["/mixed"]["security"] == [{"key": [], "partner": []}]
        assert operations["/mixed"]["x-semblance-security"]["alternatives"] == [
            ["key", "partner"],
            ["custom", "partner"],
        ]
        for path, omitted in (
            ("/custom", ["custom"]),
            ("/mixed", ["custom", "partner"]),
        ):
            operation = operations[path]
            assert operation["x-semblance-security"]["unrepresentableAlternatives"] == [
                omitted
            ]
            assert operation["description"].startswith(f"{description}\n\n")
            assert operation["description"].count("x-semblance-security") == 1

        assert client.get("/anonymous").status_code == 200
        assert client.get("/key").status_code == 401
        assert client.get("/key", headers=key).status_code == 200
        assert client.get("/custom").status_code == 401
        assert client.get("/custom", headers=custom).status_code == 200
        assert client.get("/mixed", headers=key).status_code == 401
        assert client.get("/mixed", headers=key | partner).status_code == 200
        assert client.get("/mixed", headers=custom | partner).status_code == 200


def test_post_collection_and_offset_pages_count_visible_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = SecurityProfile(
        principals={"alice": Principal("alice", tenant="blue")},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Test-Key",
                credentials=(FixtureCredential("a", "alice", "fixture-alice"),),
            )
        },
        default=SecurityPolicy(requirements=(("key",),), tenant_field="tenant"),
    )

    class Row(BaseModel):
        tenant: str

    class Page(BaseModel):
        offset: int = 0
        limit: int = 1

    rows = iter(("red", "blue") + ("red",) * 5 + ("blue", "red", "blue", "blue"))
    monkeypatch.setattr(
        factory, "_build_with_computed", lambda *args: Row(tenant=next(rows))
    )
    api = SemblanceAPI(security_profile=profile, max_generation_attempts=10)
    api.post("/search", input=Query, output=list[Row], list_count=1)(lambda: None)
    api.get("/page", input=Page, output=PaginatedResponse[Row])(lambda: None)
    headers = {"X-Test-Key": "fixture-alice"}
    with make_client(api.as_fastapi()) as client:
        search = client.post("/search", headers=headers, json={})
        assert search.status_code == 200
        assert search.json() == [{"tenant": "blue"}]
        page = client.get("/page", headers=headers)
        assert page.json() == {
            "items": [{"tenant": "blue"}],
            "total": 1,
            "limit": 1,
            "offset": 0,
        }
        second = client.get("/page", headers=headers, params={"offset": 1})
        assert second.json()["items"] == [{"tenant": "blue"}]
        assert second.json()["total"] == 2


def test_security_profiles_filter_project_and_protect_state() -> None:
    alice = Principal("alice", tenant="blue")
    bob = Principal("bob", tenant="red")
    admin = Principal("admin", tenant="blue", roles={"admin"})
    access = CredentialScheme(
        "api_key",
        name="X-Test-Key",
        credentials=(
            FixtureCredential("a", "alice", "alice-fixture"),
            FixtureCredential("b", "bob", "bob-fixture"),
            FixtureCredential("c", "admin", "admin-fixture"),
        ),
    )
    policy = SecurityPolicy(
        requirements=(("key",),),
        tenant_field="tenant",
        conceal=True,
        write_roles={"private_reference": {"admin"}},
        response_projections=(
            ResponseProjection(Invoice, {"admin"}),
            ResponseProjection(PublicInvoice),
        ),
    )
    profile = SecurityProfile(
        principals={p.subject: p for p in (alice, bob, admin)},
        schemes={"key": access},
        default=policy,
    )
    api = SemblanceAPI(stateful=True, security_profile=profile)
    api.post("/invoices", input=InvoiceInput, output=Invoice)(lambda: None)
    api.get("/invoices/{id}", input=Query, output=Invoice)(lambda: None)
    api.get("/invoices", input=Query, output=list[Invoice])(lambda: None)
    api.patch("/invoices/{id}", input=InvoiceInput, output=Invoice)(lambda: None)
    app = api.as_fastapi()
    client = make_client(app)

    def auth(name: str) -> dict[str, str]:
        return {"X-Test-Key": f"{name}-fixture"}

    assert client.get("/invoices").status_code == 401
    created = client.post(
        "/invoices",
        headers=auth("admin"),
        json={"id": "blue-invoice", "tenant": "blue", "amount": 37},
    )
    assert created.status_code == 200
    assert created.json()["private_reference"] == "fixture reference"
    assert created.json()["internal_status"] == "fixture status"
    red = client.post(
        "/invoices",
        headers=auth("bob"),
        json={"id": "red-invoice", "tenant": "red", "amount": 45},
    )
    assert red.status_code == 200
    assert client.get("/invoices", headers=auth("alice")).json() == [
        {"id": "blue-invoice", "amount": 37},
    ]
    path = "/invoices/blue-invoice"
    response = client.get(path, headers=auth("alice"))
    assert response.status_code == 200
    assert response.json() == {"id": "blue-invoice", "amount": 37}
    assert response.headers["Cache-Control"] == "private, no-store"
    assert client.get(path, headers=auth("bob")).status_code == 404
    denied = client.patch(
        path,
        headers=auth("alice"),
        json={"tenant": "blue", "amount": 99, "private_reference": "changed"},
    )
    assert denied.status_code == 403
    assert client.get(path, headers=auth("admin")).json() == created.json()
    updated = client.patch(
        path,
        headers=auth("admin"),
        json={"tenant": "blue", "amount": 71, "private_reference": "updated"},
    )
    assert updated.status_code == 200
    assert client.get(path, headers=auth("alice")).json() == {
        "id": "blue-invoice",
        "amount": 71,
    }
    runtime = app.state.security
    assert any(
        event.request_id == denied.headers["X-Request-ID"]
        and event.reason == "write_field_denied"
        for event in runtime.audit_events
    )
    assert "alice-fixture" not in repr(runtime.audit_events)
    schema = app.openapi()
    operation = schema["paths"]["/invoices/{id}"]["get"]
    assert operation["security"] == [{"key": []}]
    schemas = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert {"$ref": "#/components/schemas/PublicInvoice"} in schemas["anyOf"]


@pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE"])
@pytest.mark.parametrize("verbose_errors", [False, True])
def test_stateful_concealed_and_missing_responses_match(
    method: str, verbose_errors: bool
) -> None:
    path = "/invoices/{id}"
    profile = SecurityProfile(
        operations={
            f"{method} {path}": SecurityPolicy(
                requirements=((),),
                conceal=True,
                resource_check=lambda _, item: (
                    isinstance(item, Invoice) and item.tenant == "blue"
                ),
            ),
        },
    )
    api = SemblanceAPI(
        stateful=True, security_profile=profile, verbose_errors=verbose_errors
    )
    api.post("/invoices", input=InvoiceInput, output=Invoice)(lambda: None)
    api.get(path, input=Query, output=Invoice)(lambda: None)
    api.patch(path, input=InvoiceInput, output=Invoice)(lambda: None)
    api.delete(path, input=Query)(lambda: None)
    app = api.as_fastapi()
    with make_client(app) as client:
        for tenant in ("blue", "red"):
            created = client.post(
                "/invoices", json={"id": tenant, "tenant": tenant, "amount": 37}
            )
            assert created.status_code == 200

        body = {"tenant": "blue", "amount": 71} if method == "PATCH" else None
        present = client.request(method, "/invoices/blue", json=body)
        assert present.status_code == (204 if method == "DELETE" else 200)
        missing = client.request(method, "/invoices/absent", json=body)
        concealed = client.request(method, "/invoices/red", json=body)

    assert missing.status_code == concealed.status_code == 404
    assert missing.json() == concealed.json() == {"detail": "Not found"}
    assert missing.headers.keys() == concealed.headers.keys()
    for response, reason in (
        (missing, "resource_not_found"),
        (concealed, "resource_denied"),
    ):
        assert response.headers["Content-Type"] == "application/json"
        request_id = response.headers["X-Request-ID"]
        assert UUID(request_id).hex == request_id
        assert [
            event.reason
            for event in app.state.security.audit_events
            if event.request_id == request_id and event.status == 404
        ] == [reason]


def test_combined_identity_cannot_borrow_client_scopes_or_tenant() -> None:
    user = Principal("alice", tenant="blue")
    blue_app = Principal(
        "blue-app",
        kind="service",
        tenant="blue",
        client_ids={"registered-blue-app"},
        delegated_subjects={"alice"},
    )
    red_app = Principal(
        "red-app",
        kind="service",
        tenant="red",
        client_ids={"registered-red-app"},
        delegated_subjects={"alice"},
    )
    verifiers = {
        "cert": CredentialScheme(
            "api_key",
            name="X-Test-Cert",
            credentials=(
                FixtureCredential(
                    "blue-cert", "blue-app", "blue-fixture", scopes={"read", "write"}
                ),
                FixtureCredential(
                    "red-cert", "red-app", "red-fixture", scopes={"read", "write"}
                ),
            ),
        ),
        "token": CredentialScheme(
            "bearer",
            credentials=(
                FixtureCredential(
                    "blue-token",
                    "alice",
                    "blue-token-fixture",
                    scopes={"read"},
                    client_id="registered-blue-app",
                ),
                FixtureCredential(
                    "red-token",
                    "alice",
                    "red-token-fixture",
                    scopes={"read"},
                    client_id="registered-red-app",
                ),
            ),
        ),
    }
    requirements = (
        SecurityRequirement(
            ("cert", "token"), subject_scheme="token", client_scheme="cert"
        ),
    )
    api = SemblanceAPI(
        security_profile=SecurityProfile(
            principals={p.subject: p for p in (user, blue_app, red_app)},
            schemes=verifiers,
            default=SecurityPolicy(requirements=requirements, scopes={"read"}),
            operations={
                "GET /admin": SecurityPolicy(
                    requirements=requirements, scopes={"write"}
                )
            },
        )
    )
    api.get("/records", input=Query, output=Query)(lambda: None)
    api.get("/admin", input=Query, output=Query)(lambda: None)
    app = api.as_fastapi()
    client = make_client(app)

    def request(path: str, color: str, token_color: str):
        return client.get(
            path,
            headers={
                "X-Test-Cert": f"{color}-fixture",
                "Authorization": f"Bearer {token_color}-token-fixture",
            },
        )

    assert request("/records", "blue", "blue").status_code == 200
    assert request("/admin", "blue", "blue").status_code == 403
    assert request("/records", "blue", "red").status_code == 403
    assert request("/records", "red", "red").status_code == 403
    events = app.state.security.audit_events
    assert events[-1].subject == "alice"
    assert events[-1].client == "red-app"
    assert events[-1].reason == "credential_binding_mismatch"


@pytest.mark.parametrize(
    ("query_requirements", "read_schemes"),
    [
        ((("key", "token"),), ("key",)),
        ((("key",), ("token",)), ("key", "token")),
        ((("key", "token"), ("badge",)), ("key", "badge")),
    ],
)
def test_secondary_read_keeps_verified_credential_scope_limits(
    query_requirements: tuple[tuple[str, ...], ...], read_schemes: tuple[str, ...]
) -> None:
    runtime = SecurityRuntime(
        SecurityProfile(
            principals={"alice": Principal("alice")},
            schemes={
                "key": CredentialScheme(
                    "api_key",
                    name="X-Key",
                    credentials=(
                        FixtureCredential("key", "alice", "key", scopes={"a", "b"}),
                    ),
                ),
                "token": CredentialScheme(
                    "bearer",
                    credentials=(
                        FixtureCredential("token", "alice", "token", scopes={"a"}),
                    ),
                ),
                "badge": CredentialScheme(
                    "api_key",
                    name="X-Badge",
                    credentials=(
                        FixtureCredential("badge", "alice", "badge", scopes={"a", "b"}),
                    ),
                ),
            },
            operations={
                "POST /query": SecurityPolicy(requirements=query_requirements),
                "GET /objects": SecurityPolicy(
                    requirements=(read_schemes,), scopes={"a"}
                ),
                "GET /restricted": SecurityPolicy(
                    requirements=(read_schemes,), scopes={"b"}
                ),
            },
        )
    )
    request = Request(
        {
            "type": "http",
            "headers": [
                (b"x-key", b"key"),
                (b"authorization", b"Bearer token"),
                (b"x-badge", b"badge"),
            ],
        }
    )
    context = asyncio.run(runtime.authenticate(request, "POST /query"))
    reader = runtime.read_context(context, "GET /objects")
    assert reader is not None
    assert reader.scopes == {"a"}
    assert runtime.read_context(context, "GET /restricted") is None


@pytest.mark.parametrize(
    ("tenants", "visible_ids", "next_token"),
    [
        (("blue", "blue"), ["0", "1"], "generated-next"),
        (("blue", "red"), ["0"], None),
        (("red", "red"), [], None),
    ],
)
def test_generated_page_slice_filters_rows_before_projection(
    tmp_path: Path,
    tenants: tuple[str, ...],
    visible_ids: list[str],
    next_token: str | None,
) -> None:
    fixture = tmp_path / "page.json"
    fixture.write_text(
        json.dumps(
            {
                "items": [
                    InvoiceInput(id=str(index), tenant=tenant, amount=1).model_dump()
                    for index, tenant in enumerate(tenants)
                ],
                "next_page_token": "generated-next",
            }
        ),
        encoding="utf-8",
    )

    class InvoicePage(PageSlice[Invoice]):
        items: Annotated[list[Invoice], FromJsonFixture(str(fixture), pointer="/items")]
        next_page_token: Annotated[
            str | None, FromJsonFixture(str(fixture), pointer="/next_page_token")
        ] = None

    profile = SecurityProfile(
        principals={"alice": Principal("alice", tenant="blue")},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Key",
                credentials=(FixtureCredential("k", "alice", "fixture"),),
            )
        },
        default=SecurityPolicy(
            requirements=(("key",),),
            tenant_field="tenant",
            response_projections=(ResponseProjection(PublicInvoice),),
        ),
    )
    api = SemblanceAPI(security_profile=profile)
    api.get("/invoices", input=Query, output=InvoicePage)(lambda: None)
    with make_client(api.as_fastapi()) as client:
        response = client.get("/invoices", headers={"X-Key": "fixture"})

    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": invoice_id, "amount": 1} for invoice_id in visible_ids],
        "next_page_token": next_token,
    }


def test_stateful_page_slice_write_saves_rows_hidden_from_the_writer(
    tmp_path: Path,
) -> None:
    fixture = tmp_path / "stateful-page.json"
    fixture.write_text(
        json.dumps(
            [
                InvoiceInput(id="visible", tenant="blue", amount=1).model_dump(),
                InvoiceInput(id="hidden", tenant="red", amount=1).model_dump(),
            ]
        ),
        encoding="utf-8",
    )

    class InvoicePage(PageSlice[Invoice]):
        id: Annotated[str, FromInput("id")]
        items: Annotated[list[Invoice], FromJsonFixture(str(fixture))]
        next_page_token: Annotated[str | None, FromInput("page_token")] = None

    class PageInput(Query):
        id: str = "one"

    profile = SecurityProfile(
        principals={"alice": Principal("alice", tenant="blue")},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Key",
                credentials=(FixtureCredential("k", "alice", "fixture"),),
            )
        },
        default=SecurityPolicy(requirements=(("key",),)),
        operations={
            "POST /pages": SecurityPolicy(
                requirements=(("key",),),
                resource_check=lambda ctx, value: (
                    isinstance(value, InvoicePage)
                    or value.tenant == ctx.principal.tenant
                ),
            )
        },
    )
    api = SemblanceAPI(security_profile=profile, stateful=True)
    api.post("/pages", input=PageInput, output=InvoicePage)(lambda: None)
    api.get("/pages/{id}", input=PageInput, output=InvoicePage)(lambda: None)
    headers = {"X-Key": "fixture"}
    with make_client(api.as_fastapi()) as client:
        written = client.post("/pages", headers=headers, json={"page_token": "next"})
        assert written.status_code == 200
        assert [row["id"] for row in written.json()["items"]] == ["visible"]
        assert written.json()["next_page_token"] is None

        stored = client.get("/pages/one", headers=headers)
        assert stored.status_code == 200
        assert [row["id"] for row in stored.json()["items"]] == ["visible", "hidden"]
        assert stored.json()["next_page_token"] == "next"


def test_filtered_page_slice_must_satisfy_its_model_constraints(
    tmp_path: Path,
) -> None:
    fixture = tmp_path / "nonempty-page.json"
    fixture.write_text(
        json.dumps([InvoiceInput(id="hidden", tenant="red", amount=1).model_dump()]),
        encoding="utf-8",
    )

    class NonemptyPage(PageSlice[Invoice]):
        items: Annotated[
            list[Invoice],
            Field(min_length=1),
            FromJsonFixture(str(fixture)),
        ]

    profile = SecurityProfile(
        default=SecurityPolicy(requirements=((),), tenant_field="tenant"),
    )
    api = SemblanceAPI(security_profile=profile, validate_responses=True)
    api.get("/pages", input=Query, output=NonemptyPage)(lambda: None)
    app = api.as_fastapi()
    with make_client(app) as client:
        response = client.get("/pages")

    assert response.status_code == 500
    assert response.json() == {"detail": "Request rejected"}
    assert app.state.security.audit_events[-1].reason == "invalid_filtered_page"


def test_private_fixture_pages_do_not_emit_a_cursor_for_an_invisible_page() -> None:
    blue = Principal("alice", tenant="blue")
    req = SecurityPolicy(
        requirements=(("key",),),
        tenant_field="tenant",
        response_projections=(ResponseProjection(PublicInvoice),),
    )
    page_table = PageTable(
        pages={
            None: [
                Invoice(
                    id="first", amount=1, tenant="blue", private_reference="private"
                )
            ],
            "red": [
                Invoice(
                    id="second", amount=2, tenant="red", private_reference="private"
                )
            ],
            "blue": [
                Invoice(
                    id="third", amount=3, tenant="blue", private_reference="private"
                )
            ],
        },
        next_tokens={None: "red", "red": "blue"},
    )
    profile = SecurityProfile(
        principals={"alice": blue},
        schemes={
            "key": CredentialScheme(
                "api_key",
                name="X-Key",
                credentials=(FixtureCredential("k", "alice", "fixture"),),
            )
        },
        default=req,
    )
    api = SemblanceAPI(security_profile=profile)
    api.get("/invoices", input=Query, output=PageSlice[Invoice], page_table=page_table)(
        lambda: None
    )
    client = make_client(api.as_fastapi())
    response = client.get("/invoices", headers={"X-Key": "fixture"})
    assert response.json() == {
        "items": [{"id": "first", "amount": 1}],
        "next_page_token": "blue",
    }
    assert (
        client.get("/invoices?page_token=red", headers={"X-Key": "fixture"}).status_code
        == 400
    )
    assert client.get(
        "/invoices?page_token=blue", headers={"X-Key": "fixture"}
    ).json() == {
        "items": [{"id": "third", "amount": 3}],
        "next_page_token": None,
    }


@pytest.mark.parametrize("annotated", [False, True])
def test_verifier_extension_and_scenarios_are_instance_local(annotated: bool) -> None:
    def verify(request: Request, runtime: SecurityRuntime) -> CredentialEvidence | None:
        return (
            CredentialEvidence("alice", "test-hook")
            if request.headers.get("X-Test")
            else None
        )

    profile = SecurityProfile(
        principals={"alice": Principal("alice")},
        schemes={"fixture": CredentialScheme("custom", verifier=verify)},
        operations={"GET /route": SecurityPolicy(requirements=(("fixture",),))},
        scenarios={"GET /route": (SecurityOutcome(503), SecurityOutcome(200))},
    )
    api = SemblanceAPI(security_profile=profile)
    if annotated:

        @api.get("/route", dependencies=[Depends(profile.require("GET /route"))])
        def check() -> Query:
            raise AssertionError("declaration called")
    else:
        api.get("/route", input=Query, output=Query)(lambda: None)
    first = api.as_fastapi()
    second = api.as_fastapi()
    one, two = make_client(first), make_client(second)
    assert one.get("/route", headers={"X-Test": "fixture"}).status_code == 503
    assert one.get("/route", headers={"X-Test": "fixture"}).status_code == 200
    assert two.get("/route", headers={"X-Test": "fixture"}).status_code == 503
    first.state.security.reset()
    assert one.get("/route", headers={"X-Test": "fixture"}).status_code == 503

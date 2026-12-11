"""Fixture login and resource rules on native Foundry routes."""

import base64
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from fastapi import BackgroundTasks
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import BaseModel, Field

from semblance.oauth_http import OAuthLoginConfig, OAuthTestUser
from semblance.oidc import OIDCProvider
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    ResponseProjection,
    SecurityPolicy,
    SecurityProfile,
)
from semblance_foundry import (
    FoundryMock,
    FoundryMockConfig,
    FoundryProject,
    OAuthPublicClient,
)

_QUERY = "/api/v2/ontologies/acme/queries/employeesByOffice/execute"
_OBJECTS = "/api/v2/ontologies/acme/objects/Employee"
_QUERY_POLICY = "POST /api/v2/ontologies/{ontology}/queries/{queryApiName}/execute"
_OBJECT_POLICY = "GET /api/v2/ontologies/{ontology}/objects/{objectType}"
_TYPE_POLICY = "GET /api/v2/ontologies/{ontology}/objectTypes/{objectType}"
_LINK_TYPE_POLICY = _TYPE_POLICY + "/outgoingLinkTypes/{linkType}"
_OAUTH = "/multipass/api/oauth2"


class PublicEmployee(BaseModel):
    employee_id: str = Field(alias="employeeId")


@pytest.mark.parametrize(
    ("result_type", "cache_control"),
    [
        ("dict", None),
        ("pydantic", None),
        ("dataclass", None),
        ("response", None),
        ("response", "private, max-age=30"),
    ],
)
def test_query_projection_shapes_the_result_instead_of_its_input(
    result_type: str,
    cache_control: str | None,
) -> None:
    class ReportRow(BaseModel):
        id: str

    class Report(BaseModel):
        count: int
        data: list[ReportRow]

    class CallbackReport(Report):
        count: int = Field(serialization_alias="totalCount")
        internal: bytes

    @dataclass
    class CallbackRecord:
        count: int
        data: list[dict[str, str]]
        internal: bytes

    profile = SecurityProfile(
        operations={
            _QUERY_POLICY: SecurityPolicy(
                requirements=((),), response_projections=(ResponseProjection(Report),)
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    background_calls: list[str] = []

    def report(parameters, state):
        employees = state.list_objects("acme", "Employee")
        result = {
            "count": len(employees),
            "data": [
                {"id": employee.primary_key, "label": "callback fixture"}
                for employee in employees
            ],
            "internal": b"\xff",
        }
        if result_type == "pydantic":
            return CallbackReport(**result)
        if result_type == "dataclass":
            return CallbackRecord(**result)
        if result_type == "response":
            headers = {"x-fixture": "callback"}
            if cache_control is not None:
                headers["cache-control"] = cache_control
            background = BackgroundTasks()
            background.add_task(background_calls.append, "completed")
            response = JSONResponse(
                {**result, "internal": "fixture"},
                status_code=201,
                headers=headers,
                background=background,
            )
            response.set_cookie("first", "one")
            response.set_cookie("second", "two")
            return response
        return result

    mock.register_query("employeesByOffice", report)
    with TestClient(mock.as_fastapi()) as client:
        response = client.post(_QUERY, json={"parameters": {}})
        assert response.status_code == (201 if result_type == "response" else 200)
        assert response.json() == {
            "count": 4,
            "data": [{"id": str(index)} for index in range(1, 5)],
        }
        assert response.headers["cache-control"] == (
            cache_control or "private, no-store"
        )
        if result_type == "response":
            assert [
                (name, value)
                for name, value in response.headers.raw
                if name in {b"x-fixture", b"set-cookie"}
            ] == [
                (b"x-fixture", b"callback"),
                (b"set-cookie", b"first=one; Path=/; SameSite=lax"),
                (b"set-cookie", b"second=two; Path=/; SameSite=lax"),
            ]
            assert response.headers.get_list("content-length") == [
                str(len(response.content))
            ]
            assert background_calls == ["completed"]


@pytest.mark.parametrize(
    "query_requirements", [(("first",), ("read",)), (("read",), ("first",))]
)
def test_query_reads_choose_a_verified_credential_and_keep_validated_properties(
    query_requirements: tuple[tuple[str, ...], ...],
) -> None:
    class Metadata(BaseModel):
        code: int
        team: str

    class DetailMetadata(BaseModel):
        code: int
        title: str

    class Employee(BaseModel):
        employee_id: int = Field(alias="employeeId")
        metadata: Metadata

    class EmployeeDetail(BaseModel):
        employee_id: int = Field(alias="employeeId")
        metadata: DetailMetadata
        name: str

    profile = SecurityProfile(
        principals={"reader": Principal("reader")},
        schemes={
            name: CredentialScheme(
                "api_key",
                name=f"X-{name}",
                credentials=(FixtureCredential(name, "reader", name, scopes=scopes),),
            )
            for name, scopes in (("first", set()), ("read", {"employees"}))
        },
        operations={
            _QUERY_POLICY: SecurityPolicy(requirements=query_requirements),
            _OBJECT_POLICY: SecurityPolicy(
                requirements=(("read",),),
                scopes={"employees"},
                response_projections=(ResponseProjection(Employee),),
            ),
            _OBJECT_POLICY + "/{primaryKey}": SecurityPolicy(
                requirements=(("read",),),
                scopes={"employees"},
                response_projections=(ResponseProjection(EmployeeDetail),),
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    for employee in mock.state.list_objects("acme", "Employee"):
        employee.properties["metadata"] = {
            "code": "7",
            "team": "hq",
            "title": "engineer",
        }
    mock.register_query(
        "employeesByOffice",
        lambda parameters, state: {
            "value": [row.properties for row in state.list_objects("acme", "Employee")]
        },
    )
    with TestClient(mock.as_fastapi(), headers={"X-first": "first"}) as client:
        response = client.post(
            _QUERY, headers={"X-read": "read"}, json={"parameters": {}}
        )
        assert response.status_code == 200
        assert response.json() == {
            "value": [{"employeeId": n, "metadata": {"code": 7}} for n in range(1, 5)]
        }
        assert client.post(_QUERY, json={"parameters": {}}).json() == {"value": []}


def test_query_links_follow_link_endpoint_operation_and_resource_grants() -> None:
    scheme = CredentialScheme(
        "api_key",
        name="X-Reader",
        credentials=tuple(
            FixtureCredential(name, name, name) for name in ("reader", "linked")
        ),
    )
    profile = SecurityProfile(
        principals={
            "reader": Principal("reader"),
            "linked": Principal("linked", roles={"links"}),
        },
        schemes={"reader": scheme},
        default=SecurityPolicy(requirements=(("reader",),)),
        operations={
            _OBJECT_POLICY + "/{primaryKey}/links/{linkType}": SecurityPolicy(
                requirements=(("reader",),),
                roles={"links"},
                resource_check=lambda context, obj: (
                    obj["officeId"] != "lab" or obj["object_type"] == "Employee"
                ),
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    mock.state.add_object_type("acme", "Audit", "auditId")
    mock.state.add_objects("acme", "Audit", [{"auditId": "1"}])
    mock.register_query(
        "employeesByOffice",
        lambda parameters, state: {
            "value": [
                [member.primary_key, office.primary_key]
                for member in state.list_objects("acme", "Employee")
                for office in state.linked_objects(
                    "acme", "Employee", member.primary_key, "worksAt"
                )
            ]
        },
    )
    with TestClient(mock.as_fastapi()) as client:
        reader = {"X-Reader": "reader"}
        linked = {"X-Reader": "linked"}
        assert client.get(_OBJECTS + "/1", headers=reader).status_code == 200
        assert (
            client.get(_OBJECTS + "/1/links/worksAt", headers=reader).status_code == 403
        )
        assert client.post(_QUERY, headers=reader, json={"parameters": {}}).json() == {
            "value": [],
        }
        assert (
            client.get(_OBJECTS + "/3/links/worksAt", headers=linked).json()["data"]
            == []
        )
        assert client.post(_QUERY, headers=linked, json={"parameters": {}}).json() == {
            "value": [["1", "hq"], ["2", "hq"]],
        }


def test_filters_objects_before_pagination_and_denies_query_before_callback() -> None:
    fixture_scheme = CredentialScheme(
        "api_key",
        name="X-Fixture-Key",
        credentials=(
            FixtureCredential("a", "alice", "fixture-alice"),
            FixtureCredential("b", "bob", "fixture-bob"),
            FixtureCredential("c", "outside", "fixture-outside"),
        ),
    )
    mock = FoundryMock(
        FoundryMockConfig(
            security_projects=(
                FoundryProject("demo-project", {"acme"}, {"reader"}, {"query"}),
            ),
            security=SecurityProfile(
                principals={
                    "alice": Principal("alice", tenant="hq", roles={"reader", "query"}),
                    "bob": Principal("bob", tenant="lab", roles={"reader"}),
                    "outside": Principal("outside", tenant="lab"),
                },
                schemes={"fixture": fixture_scheme},
                default=SecurityPolicy(requirements=(("fixture",),)),
                operations={
                    "GET /api/v2/ontologies/{ontology}/objects/{objectType}": SecurityPolicy(
                        requirements=(("fixture",),),
                        tenant_field="officeId",
                        response_projections=(ResponseProjection(PublicEmployee),),
                    ),
                },
            ),
        )
    ).load_bundled_fixture()
    invocations = []

    def execute(parameters, state):
        invocations.append(parameters)
        return {
            "value": [
                employee.properties
                for employee in state.list_objects("acme", "Employee")
            ]
        }

    mock.register_query("employeesByOffice", execute)
    with TestClient(mock.as_fastapi()) as client:
        lab = {"X-Fixture-Key": "fixture-bob"}
        hq = {"X-Fixture-Key": "fixture-alice"}
        first = client.get(_OBJECTS, headers=lab, params={"pageSize": 1})
        assert first.status_code == 200
        assert first.json()["data"][0]["employeeId"] == "3"
        assert "officeId" not in first.json()["data"][0]
        cursor = first.json()["nextPageToken"]
        assert (
            client.get(_OBJECTS, headers=hq, params={"pageToken": cursor}).status_code
            == 400
        )
        outside = {"X-Fixture-Key": "fixture-outside"}
        assert client.get("/api/v2/ontologies/acme", headers=outside).status_code == 404
        assert client.get("/api/v2/ontologies", headers=outside).json()["data"] == []
        denied = client.post(_QUERY, headers=lab, json={"parameters": {}})
        assert denied.status_code == 403
        assert denied.json()["errorCode"] == "PERMISSION_DENIED"
        assert "X-Request-ID" in denied.headers
        assert invocations == []
        assert client.post(_QUERY, headers=hq, json={"parameters": {}}).json() == {
            "value": [{"employeeId": "1"}, {"employeeId": "2"}]
        }
        assert invocations == [{}]


def _assert_matching_not_found(
    concealed: Response,
    missing: Response,
    error_name: str,
    parameters: dict[str, str],
) -> None:
    public_body = {
        "errorCode": "NOT_FOUND",
        "errorName": error_name,
        "parameters": parameters,
    }
    instance_ids = []
    public_headers = []
    for response in (concealed, missing):
        assert response.status_code == 404
        body = response.json()
        instance_id = body.pop("errorInstanceId")
        assert UUID(instance_id).version == 5
        instance_ids.append(instance_id)
        assert body == public_body
        headers = dict(response.headers)
        assert re.fullmatch(r"req-42-\d+", headers.pop("x-request-id"))
        public_headers.append(headers)
    assert instance_ids[0] != instance_ids[1]
    assert public_headers[0] == public_headers[1]
    assert public_headers[0]["content-type"] == "application/json"


def _assert_resource_denial(mock: FoundryMock, response: Response, reason: str) -> None:
    assert mock.security is not None
    event = mock.security.audit_events[-1]
    assert event.request_id == response.headers["x-request-id"]
    assert (event.result, event.status, event.reason) == (
        "deny",
        response.status_code,
        reason,
    )


@pytest.mark.parametrize(
    ("suffix", "use_rid"),
    [("", False), ("", True), ("/objects/Employee/1", False)],
    ids=["ontology-name", "ontology-rid", "nested-object"],
)
def test_project_hidden_ontology_uses_the_missing_ontology_envelope(
    suffix: str, use_rid: bool
) -> None:
    mock = FoundryMock(
        FoundryMockConfig(
            security_projects=(FoundryProject("demo-project", {"acme"}, {"reader"}),),
            security=SecurityProfile(default=SecurityPolicy(requirements=((),))),
        )
    ).load_bundled_fixture()
    ontology = mock.state.ontologies["acme"]
    identifier = ontology.rid if use_rid else ontology.api_name
    path = f"/api/v2/ontologies/{identifier}{suffix}"
    with TestClient(mock.as_fastapi()) as client:
        concealed = client.get(path)
        _assert_resource_denial(mock, concealed, "project_visibility")
        del mock.state.ontologies["acme"]
        missing = client.get(path)
    _assert_matching_not_found(
        concealed, missing, "OntologyNotFound", {"ontology": identifier}
    )


@pytest.mark.parametrize(
    ("suffix", "policy_suffix"),
    [("", ""), ("/links/worksAt", "/links/{linkType}")],
    ids=["detail", "link-source"],
)
@pytest.mark.parametrize("conceal", [True, False], ids=["hidden", "explicit"])
def test_object_denial_respects_concealment(
    suffix: str, policy_suffix: str, conceal: bool
) -> None:
    profile = SecurityProfile(
        operations={
            f"{_OBJECT_POLICY}/{{primaryKey}}{policy_suffix}": SecurityPolicy(
                requirements=((),),
                resource_check=lambda context, resource: False,
                conceal=conceal,
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    path = f"{_OBJECTS}/1{suffix}"
    with TestClient(mock.as_fastapi()) as client:
        denied = client.get(path)
        _assert_resource_denial(mock, denied, "resource_denied")
        if not conceal:
            assert denied.status_code == 403
            body = denied.json()
            assert UUID(body.pop("errorInstanceId")).version == 5
            assert body == {
                "errorCode": "PERMISSION_DENIED",
                "errorName": "PermissionDenied",
                "parameters": {},
            }
            return
        del mock.state.objects["acme", "Employee", "1"]
        missing = client.get(path)
    _assert_matching_not_found(
        denied, missing, "ObjectNotFound", {"objectType": "Employee", "primaryKey": "1"}
    )


def test_type_policies_compose_with_instance_reads_and_query_visibility() -> None:
    class PublicRow(BaseModel):
        name: str

    identities = {
        "reader": {"reader", "works-at"},
        "type-reader": {"reader", "office"},
        "link-reader": {"reader", "office", "works-at"},
    }
    requirements = (("fixture",),)
    profile = SecurityProfile(
        principals={
            subject: Principal(subject, tenant="hq", roles=roles)
            for subject, roles in identities.items()
        },
        schemes={
            "fixture": CredentialScheme(
                "api_key",
                name="X-Reader",
                credentials=tuple(
                    FixtureCredential(subject, subject, subject)
                    for subject in identities
                ),
            )
        },
        default=SecurityPolicy(requirements=requirements),
        operations={
            _TYPE_POLICY: SecurityPolicy(
                requirements=requirements,
                conceal=True,
                resource_check=lambda ctx, record: (
                    record.api_name != "Office" or "office" in ctx.principal.roles
                ),
            ),
            _LINK_TYPE_POLICY: SecurityPolicy(
                requirements=requirements,
                roles={"works-at"},
                conceal=True,
            ),
            _OBJECT_POLICY: SecurityPolicy(
                requirements=requirements,
                tenant_field="officeId",
                response_projections=(ResponseProjection(PublicRow),),
            ),
            _OBJECT_POLICY + "/{primaryKey}": SecurityPolicy(
                requirements=requirements,
                tenant_field="officeId",
                conceal=True,
            ),
            _OBJECT_POLICY.replace("GET ", "POST ") + "/search": SecurityPolicy(
                requirements=requirements,
                tenant_field="officeId",
            ),
        },
    )
    mock = FoundryMock(
        FoundryMockConfig(
            security=profile,
            security_projects=(FoundryProject("demo-project", {"acme"}, {"reader"}),),
        )
    ).load_bundled_fixture()

    def inspect_types(parameters, state):
        return {
            "types": [record.api_name for record in state.list_object_types("acme")],
            "employees": [
                record.properties for record in state.list_objects("acme", "Employee")
            ],
            "offices": [
                record.primary_key for record in state.list_objects("acme", "Office")
            ],
            "links": [record.api_name for record in state.list_link_types("acme")],
            "linkedOffices": [
                record.primary_key
                for record in state.linked_objects("acme", "Employee", "1", "worksAt")
            ],
        }

    mock.register_query("employeesByOffice", inspect_types)
    types = "/api/v2/ontologies/acme/objectTypes"
    offices = "/api/v2/ontologies/acme/objects/Office"
    link = f"{_OBJECTS}/1/links/worksAt"
    with TestClient(mock.as_fastapi(), headers={"X-Reader": "reader"}) as client:
        assert [rec["apiName"] for rec in client.get(types).json()["data"]] == [
            "Employee"
        ]
        for response in (
            client.get(f"{types}/Office"),
            client.get(offices),
            client.get(f"{offices}/hq"),
            client.post(f"{offices}/search", json={}),
        ):
            assert response.status_code == 404
            body = response.json()
            assert body["errorName"] == "ObjectTypeNotFound"
            assert body["parameters"] == {"ontology": "acme", "objectType": "Office"}

        first = client.get(_OBJECTS, params={"pageSize": 1}).json()
        assert [row["__primaryKey"] for row in first["data"]] == ["1"]
        second = client.get(
            _OBJECTS, params={"pageSize": 1, "pageToken": first["nextPageToken"]}
        ).json()
        assert [row["__primaryKey"] for row in second["data"]] == ["2"]
        assert "nextPageToken" not in second
        found = client.post(f"{_OBJECTS}/search", json={}).json()
        assert [row["employeeId"] for row in found["data"]] == ["1", "2"]
        assert client.get(f"{_OBJECTS}/1").status_code == 200
        assert client.get(f"{_OBJECTS}/3").status_code == 404

        for subject in ("reader", "type-reader"):
            headers = {"X-Reader": subject}
            denied = client.get(link, headers=headers)
            assert denied.status_code == 404
            assert denied.json()["errorName"] == "LinkTypeNotFound"
        assert (
            client.get(
                f"{types}/Office", headers={"X-Reader": "type-reader"}
            ).status_code
            == 200
        )
        allowed_link = client.get(link, headers={"X-Reader": "link-reader"})
        assert allowed_link.status_code == 200
        assert [row["officeId"] for row in allowed_link.json()["data"]] == ["hq"]

        for subject in identities:
            response = client.post(
                _QUERY, headers={"X-Reader": subject}, json={"parameters": {}}
            )
            assert response.status_code == 200
            assert response.json() == {
                "types": ["Employee"]
                if subject == "reader"
                else ["Employee", "Office"],
                "employees": [{"name": "Ada Lovelace"}, {"name": "Grace Hopper"}],
                "offices": [] if subject == "reader" else ["hq"],
                "links": ["worksAt"] if subject == "link-reader" else [],
                "linkedOffices": ["hq"] if subject == "link-reader" else [],
            }


@pytest.mark.parametrize("include_properties", [False, True])
def test_object_type_projection_applies_to_detail_list_and_callback(
    include_properties: bool,
) -> None:
    class PublicType(BaseModel):
        api_name: str = Field(alias="apiName")

    class PublicProperty(BaseModel):
        display_name: str = Field(alias="displayName")

    class PublicTypeWithProperties(PublicType):
        properties: dict[str, PublicProperty]

    projection = PublicTypeWithProperties if include_properties else PublicType
    profile = SecurityProfile(
        operations={
            _TYPE_POLICY: SecurityPolicy(
                requirements=((),),
                response_projections=(ResponseProjection(projection),),
            ),
        }
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()

    def inspect_type(parameters, state):
        record = state.get_object_type("acme", "Employee")
        assert record is not None
        assert (
            record.display_name,
            record.description,
            record.rid,
            record.primary_key,
        ) == (
            None,
            None,
            "",
            "",
        )
        result = {"apiName": record.api_name}
        if include_properties:
            assert all(
                prop.rid == "" and prop.description is None and prop.data_type == {}
                for prop in record.properties.values()
            )
            result["properties"] = {
                key: {"displayName": prop.display_name}
                for key, prop in record.properties.items()
            }
        else:
            assert record.properties == {}
        return result

    mock.register_query("employeesByOffice", inspect_type)
    expected = {"apiName": "Employee"}
    if include_properties:
        expected["properties"] = {
            "employeeId": {"displayName": "Employee ID"},
            "name": {"displayName": "Name"},
            "officeId": {"displayName": "Office ID"},
        }

    types = "/api/v2/ontologies/acme/objectTypes"
    with TestClient(mock.as_fastapi()) as client:
        detail = client.get(f"{types}/Employee")
        assert detail.status_code == 200
        assert detail.json() == expected

        first = client.get(types, params={"pageSize": 1})
        assert first.status_code == 200
        assert first.json()["data"] == [expected]
        assert first.json()["nextPageToken"]
        assert first.headers["cache-control"] == "private, no-store"

        query = client.post(_QUERY, json={"parameters": {}})
        assert query.status_code == 200
        assert query.json() == expected


@pytest.mark.parametrize("whole_list_projection", [False, True], ids=["items", "page"])
def test_object_type_list_composes_independent_detail_and_list_projections(
    whole_list_projection: bool,
) -> None:
    class DetailType(BaseModel):
        api_name: str = Field(alias="apiName")
        rid: str

    class ListedType(BaseModel):
        api_name: str = Field(alias="apiName")
        display_name: str = Field(alias="displayName")

    class ListedPage(BaseModel):
        data: list[ListedType]
        next_page_token: str | None = Field(default=None, alias="nextPageToken")

    list_policy = "GET /api/v2/ontologies/{ontology}/objectTypes"
    profile = SecurityProfile(
        operations={
            _TYPE_POLICY: SecurityPolicy(
                requirements=((),),
                response_projections=(ResponseProjection(DetailType),),
            ),
            list_policy: SecurityPolicy(
                requirements=((),),
                response_projections=(
                    ResponseProjection(
                        ListedPage if whole_list_projection else ListedType
                    ),
                ),
                project_whole_response=whole_list_projection,
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    types = "/api/v2/ontologies/acme/objectTypes"
    with TestClient(mock.as_fastapi()) as client:
        detail = client.get(f"{types}/Employee")
        assert detail.status_code == 200
        assert detail.json().keys() == {"apiName", "rid"}

        first = client.get(types, params={"pageSize": 1})
        assert first.status_code == 200
        token = first.json()["nextPageToken"]
        assert first.json() == {
            "data": [{"apiName": "Employee"}],
            "nextPageToken": token,
        }
        assert first.headers["cache-control"] == "private, no-store"

        second = client.get(types, params={"pageSize": 1, "pageToken": token})
        assert second.status_code == 200
        assert second.json() == {"data": [{"apiName": "Office"}]}


def test_dependent_object_type_check_keeps_verified_credential_evidence() -> None:
    profile = SecurityProfile(
        principals={"reader": Principal("reader")},
        schemes={
            name: CredentialScheme(
                "api_key",
                name=f"X-{name}",
                credentials=(FixtureCredential(name, "reader", name),),
            )
            for name in ("fixture", "extra")
        },
        default=SecurityPolicy(requirements=(("fixture", "extra"),)),
        operations={
            _TYPE_POLICY: SecurityPolicy(
                requirements=(("fixture",),),
                resource_check=lambda ctx, record: (
                    ctx.verified_credentials.keys() == {"fixture"}
                    and ctx.verified_credentials["fixture"].credential_id == "fixture"
                ),
            ),
        },
    )
    mock = FoundryMock(FoundryMockConfig(security=profile)).load_bundled_fixture()
    mock.register_query(
        "employeesByOffice",
        lambda parameters, state: {
            "types": [record.api_name for record in state.list_object_types("acme")]
        },
    )
    types = "/api/v2/ontologies/acme/objectTypes"
    headers = {"X-fixture": "fixture", "X-extra": "extra"}
    with TestClient(mock.as_fastapi(), headers=headers) as client:
        assert client.get(f"{types}/Employee").status_code == 200
        assert client.get(f"{_OBJECTS}/1").status_code == 200
        listed = client.get(types)
        assert listed.status_code == 200
        assert [record["apiName"] for record in listed.json()["data"]] == [
            "Employee",
            "Office",
        ]
        query = client.post(_QUERY, json={"parameters": {}})
        assert query.status_code == 200
        assert query.json() == {"types": ["Employee", "Office"]}


@pytest.mark.parametrize("signed", [False, True], ids=["opaque", "oidc"])
def test_multipass_fixture_login_binds_user_to_protected_operation(
    signed: bool,
) -> None:
    if signed:
        pytest.importorskip("jwt")
        pytest.importorskip("cryptography")
    issuer = (
        OIDCProvider("http://testserver/_semblance/oidc", "fixture-foundry")
        if signed
        else None
    )
    callback = "http://testserver/callback"
    mock = FoundryMock(
        FoundryMockConfig(
            security=SecurityProfile(
                principals={"alice": Principal("alice", roles={"query"})},
                schemes={"multipass": CredentialScheme("oauth")},
                default=SecurityPolicy(requirements=(("multipass",),), roles={"query"}),
            ),
            oauth_clients=(OAuthPublicClient("browser", (callback,), ("api:read",)),),
            oauth_login=OAuthLoginConfig((OAuthTestUser("alice", "fixture-secret"),)),
            oauth_oidc=issuer,
        )
    ).load_bundled_fixture()
    verifier = "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    with TestClient(mock.as_fastapi(), follow_redirects=False) as client:
        prompt = client.get(
            f"{_OAUTH}/authorize",
            params={
                "client_id": "browser",
                "redirect_uri": callback,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "api:read openid" if signed else "api:read",
                "state": "fixture-state",
            },
        )
        assert prompt.status_code == 200
        match = re.search(r'name="transaction" value="([^"]+)"', prompt.text)
        assert match is not None
        consent = client.post(
            f"{_OAUTH}/consent",
            data={
                "transaction": match[1],
                "decision": "allow",
                "subject": "alice",
                "password": "fixture-secret",
            },
        )
        assert consent.status_code == 302
        code = parse_qs(urlsplit(consent.headers["location"]).query)
        token = client.post(
            f"{_OAUTH}/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "browser",
                "redirect_uri": callback,
                "code": code["code"][0],
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200
        if signed:
            assert token.json()["id_token"]
            assert client.get("/_semblance/oidc/jwks").json()["keys"]
        headers = {"Authorization": "Bearer " + token.json()["access_token"]}
        assert (
            client.post(_QUERY, headers=headers, json={"parameters": {}}).status_code
            == 200
        )

import json
from pathlib import Path
from typing import Annotated

import pytest
from fastapi import Body, Depends
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.export import export_fixtures, export_openapi
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    SecurityPolicy,
    SecurityProfile,
)
from semblance.testing import test_client as make_client


class Status(BaseModel):
    ready: bool


def test_native_binary_upload_and_stream_are_exported_without_sampling(tmp_path: Path):
    api = SemblanceAPI(stateful=True)
    uploads: dict[int, bytes] = {}
    downloads: list[int] = []
    upload_type = "application/octet-stream"
    download_type = "application/x-fixture"
    path = "/files/{file_id:int}"

    @api.native_route(path, methods=["post"], status_code=204)
    def upload(
        file_id: int, payload: Annotated[bytes, Body(media_type=upload_type)]
    ) -> Response:
        uploads[file_id] = payload
        return Response(status_code=204)

    @api.native_route(
        path,
        methods=["GET"],
        response_class=StreamingResponse,
        responses={
            200: {
                "content": {
                    download_type: {"schema": {"type": "string", "format": "binary"}}
                }
            }
        },
    )
    async def download(file_id: int) -> StreamingResponse:
        downloads.append(file_id)
        return StreamingResponse(
            iter((uploads[file_id][:2], uploads[file_id][2:])), media_type=download_type
        )

    @api.get("/status")
    def status() -> Status:
        raise AssertionError("simulation declarations are not executed")

    app = api.as_fastapi()
    assert [spec.path for spec in api.get_endpoint_specs()] == ["/status"]
    assert api.get_spec(path, "POST") is None
    with make_client(app) as client:
        assert client.post("/files/17").status_code == 422
        data = b"\x00\xff\xfe\n"
        response = client.post(
            "/files/17", content=data, headers={"Content-Type": upload_type}
        )
        assert response.status_code == 204
        assert uploads == {17: data}
        response = client.get("/files/17")
        assert response.content == data
        assert response.headers["content-type"] == download_type
        assert client.get("/status").status_code == 200

    schema = export_openapi(app, include_examples=True)
    operation = schema["paths"]["/files/{file_id}"]
    upload_schema = operation["post"]["requestBody"]["content"][upload_type]["schema"]
    assert upload_schema["type"] == "string"
    assert (
        upload_schema.get("format") == "binary"
        or upload_schema.get("contentMediaType") == upload_type
    )
    assert operation["get"]["responses"]["200"]["content"] == {
        download_type: {"schema": {"type": "string", "format": "binary"}}
    }
    export_fixtures(app, tmp_path)
    document = json.loads((tmp_path / "openapi.json").read_text())
    assert "/files/{file_id}" in document["paths"]
    assert len(list(tmp_path.glob("*.json"))) == 2
    assert uploads == {17: data}
    assert downloads == [17]


def test_native_route_uses_operation_credentials_before_running_handler():
    policy = SecurityPolicy(requirements=(("key",),))
    api = SemblanceAPI(
        security_profile=SecurityProfile(
            principals={"reader": Principal("reader")},
            schemes={
                "key": CredentialScheme(
                    "api_key",
                    name="X-Key",
                    credentials=(FixtureCredential("demo", "reader", "fixture"),),
                )
            },
            operations={"GET /download": policy},
        )
    )
    called = []

    @api.native_route("/download", methods=["GET"], response_class=Response)
    def download() -> Response:
        called.append(True)
        return Response(b"fixture", media_type="application/octet-stream")

    app = api.as_fastapi()
    with make_client(app) as client:
        assert client.get("/download").status_code == 401
        assert called == []
        assert (
            client.get("/download", headers={"X-Key": "fixture"}).content == b"fixture"
        )
    assert app.openapi()["paths"]["/download"]["get"]["security"] == [{"key": []}]


def test_native_routes_cannot_duplicate_simulations():
    api = SemblanceAPI()

    @api.native_route("/shared", methods=["get"])
    def download() -> Response:
        return Response(b"fixture")

    @api.get("/shared")
    def simulation() -> Status: ...

    with pytest.raises(ValueError, match="Duplicate GET endpoint"):
        api.as_fastapi()


@pytest.mark.parametrize("profile", [None, SecurityProfile()], ids=["none", "profile"])
def test_export_does_not_execute_a_native_route_that_shadows_a_simulation(
    tmp_path, profile
):
    api = SemblanceAPI(security_profile=profile)
    called = []

    def track_dependency():
        called.append("dependency")

    @api.native_route(
        "/files/{name:path}", methods=["GET"], dependencies=[Depends(track_dependency)]
    )
    def files(name: str) -> Response:
        called.append(name)
        return JSONResponse({"source": "native"})

    @api.get("/files/status")
    def status() -> Status: ...

    app = api.as_fastapi()
    schema = export_openapi(app, include_examples=True)
    response = schema["paths"]["/files/status"]["get"]["responses"]["200"]
    assert "example" not in response["content"]["application/json"]
    export_fixtures(app, tmp_path)
    assert list(tmp_path.glob("*.json")) == [tmp_path / "openapi.json"]
    assert called == []

    with make_client(app) as client:
        assert client.get("/files/status").json() == {"source": "native"}
    assert called == ["dependency", "status"]


def test_native_route_documents_distinct_methods_and_combines_required_guards():
    api = SemblanceAPI()
    first = APIKeyHeader(name="X-First", scheme_name="first")
    second = APIKeyHeader(name="X-Second", scheme_name="second")

    @api.native_route(
        "/download",
        methods=["GET", "HEAD"],
        dependencies=[Depends(first), Depends(second)],
    )
    def download() -> Response:
        return Response(b"fixture", media_type="application/octet-stream")

    app = api.as_fastapi()
    operations = app.openapi()["paths"]["/download"]
    assert operations["get"]["operationId"] != operations["head"]["operationId"]
    with make_client(app) as client:
        for method in ("get", "head"):
            assert operations[method]["security"] == [{"first": [], "second": []}]
            assert client.request(
                method, "/download", headers={"X-First": "one"}
            ).status_code in {401, 403}
            assert (
                client.request(
                    method, "/download", headers={"X-First": "one", "X-Second": "two"}
                ).status_code
                == 200
            )

    with pytest.raises(
        ValueError, match="operation_id requires a single native route method"
    ):
        api.native_route("/other", methods=["GET", "HEAD"], operation_id="download")


def test_native_route_rejects_policies_that_require_model_enforcement():
    api = SemblanceAPI(
        security_profile=SecurityProfile(
            default=SecurityPolicy(
                requirements=((),),
                write_roles={"content": frozenset({"editor"})},
            )
        )
    )

    @api.native_route("/upload", methods=["POST"])
    def upload() -> Response:
        return Response()

    with pytest.raises(
        ValueError, match="native routes require an operation-level security policy"
    ):
        api.as_fastapi()

import json
from pathlib import Path
from typing import Annotated

import pytest
from fastapi import Body
from fastapi.responses import Response, StreamingResponse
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

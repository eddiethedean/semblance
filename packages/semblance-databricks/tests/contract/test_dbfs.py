import base64
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock, DatabricksMockConfig
from semblance_databricks.services.dbfs import routes as dbfs_routes
from semblance_databricks.state import DbfsNode


def test_list_dbfs(client: TestClient) -> None:
    r = client.get("/api/2.0/dbfs/list", params={"path": "/mnt/acme"})
    assert r.status_code == 200
    paths = [f["path"] for f in r.json()["files"]]
    assert "/mnt/acme/readme.txt" in paths


def test_read_dbfs(client: TestClient) -> None:
    r = client.get("/api/2.0/dbfs/read", params={"path": "/mnt/acme/readme.txt"})
    assert r.status_code == 200
    data = base64.b64decode(r.json()["data"])
    assert data == b"hello"


def test_read_rejects_negative_offset(client: TestClient) -> None:
    r = client.get(
        "/api/2.0/dbfs/read",
        params={"path": "/mnt/acme/readme.txt", "offset": -1},
    )
    assert r.status_code == 400


def test_put_and_read_base64(client: TestClient) -> None:
    payload = base64.b64encode(b"world").decode()
    put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": "/mnt/acme/out.txt", "contents": payload},
    )
    assert put.status_code == 200
    read = client.get("/api/2.0/dbfs/read", params={"path": "/mnt/acme/out.txt"})
    assert base64.b64decode(read.json()["data"]) == b"world"


@pytest.mark.parametrize("use_disk", [False, True])
@pytest.mark.parametrize("directory", ["/mnt/acme", "/empty", "/implicit"])
def test_put_rejects_directory_destination(
    tmp_path: Path, use_disk: bool, directory: str
) -> None:
    config = DatabricksMockConfig(dbfs_temp_dir=str(tmp_path) if use_disk else None)
    mock = DatabricksMock(config).load_bundled_fixture()
    client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)
    mock.state.dbfs["/empty"] = DbfsNode(path="/empty", is_dir=True)
    if directory == "/implicit":
        child_put = client.post(
            "/api/2.0/dbfs/put",
            json={"path": "/implicit/child.txt", "contents": "eA=="},
        )
        assert child_put.status_code == 200

    params = {"path": directory}
    listing = client.get("/api/2.0/dbfs/list", params=params)
    assert listing.status_code == 200
    nodes = mock.state.dbfs.copy()
    revision = mock.state.revision

    put = client.post(
        "/api/2.0/dbfs/put", json={"path": directory + "/.", "contents": "eQ=="}
    )

    assert put.status_code == 400
    assert put.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert mock.state.dbfs == nodes
    assert mock.state.revision == revision
    assert client.get("/api/2.0/dbfs/read", params=params).status_code == 404
    assert client.get("/api/2.0/dbfs/list", params=params).json() == listing.json()
    for child in listing.json()["files"]:
        assert (
            client.get("/api/2.0/dbfs/read", params={"path": child["path"]}).status_code
            == 200
        )


def test_put_rejects_file_ancestor(client: TestClient, mock: DatabricksMock) -> None:
    nodes = mock.state.dbfs.copy()
    revision = mock.state.revision

    put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": "/mnt/acme/readme.txt/nested/child.txt", "contents": "eA=="},
    )

    assert put.status_code == 400
    assert put.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert mock.state.dbfs == nodes
    assert mock.state.revision == revision


def test_put_rejects_directory_already_on_disk(tmp_path: Path) -> None:
    directory = tmp_path / "empty"
    directory.mkdir()
    mock = DatabricksMock(DatabricksMockConfig(dbfs_temp_dir=str(tmp_path)))
    client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)

    put = client.post("/api/2.0/dbfs/put", json={"path": "/empty", "contents": "eA=="})

    assert put.status_code == 400
    assert put.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert directory.is_dir()
    assert not mock.state.dbfs


def test_put_rejects_oversize_content_before_base64_decode(monkeypatch) -> None:
    mock = DatabricksMock(DatabricksMockConfig(dbfs_max_bytes=2))
    client = TestClient(mock.as_fastapi())

    def unexpected_decode(*args, **kwargs):
        raise AssertionError("oversize DBFS content must be rejected before decoding")

    monkeypatch.setattr(dbfs_routes.base64, "b64decode", unexpected_decode)
    response = client.post(
        "/api/2.0/dbfs/put",
        json={
            "path": "/too-large.txt",
            "contents": base64.b64encode(b"abc").decode(),
        },
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == "MAX_BLOCK_SIZE_EXCEEDED"
    assert "/too-large.txt" not in mock.state.dbfs


@pytest.mark.parametrize(
    ("max_files", "max_bytes", "message"),
    [(1, 10, "DBFS file cap"), (10, 1, "DBFS size cap")],
)
def test_concurrent_puts_respect_workspace_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    max_files: int,
    max_bytes: int,
    message: str,
) -> None:
    mock = DatabricksMock(
        DatabricksMockConfig(
            dbfs_temp_dir=str(tmp_path),
            dbfs_max_files=max_files,
            dbfs_max_bytes=max_bytes,
        )
    )
    revision = mock.state.revision
    first = TestClient(mock.as_fastapi())
    second = TestClient(mock.as_fastapi())
    first_writing = Event()
    second_authorized = Event()
    release_first = Event()
    write = dbfs_routes._write_temp
    authorize = dbfs_routes.authorize_resource

    def pause_first_write(root: str, path: str, data: bytes) -> None:
        if path == "/first.txt":
            first_writing.set()
            assert release_first.wait(timeout=10)
        write(root, path, data)

    def mark_second_upload(request, resource, **kwargs) -> None:
        authorize(request, resource, **kwargs)
        if resource["path"] == "/second.txt":
            second_authorized.set()

    monkeypatch.setattr(dbfs_routes, "_write_temp", pause_first_write)
    monkeypatch.setattr(dbfs_routes, "authorize_resource", mark_second_upload)
    url = "/api/2.0/dbfs/put"
    with first, second, ThreadPoolExecutor(max_workers=3) as pool:
        first_upload = pool.submit(
            first.post, url, json={"path": "/first.txt", "contents": "eA=="}
        )
        try:
            assert first_writing.wait(timeout=10)
            second_upload = pool.submit(
                second.post, url, json={"path": "/second.txt", "contents": "eQ=="}
            )
            assert second_authorized.wait(timeout=10)
            jobs = pool.submit(second.get, "/api/2.2/jobs/list")
            assert jobs.result(timeout=2).status_code == 200
            try:
                second_upload.result(timeout=0.5)
            except TimeoutError:
                pass
        finally:
            release_first.set()
        assert first_upload.result(timeout=10).status_code == 200
        rejected = second_upload.result(timeout=10)

    assert rejected.status_code == 400
    assert rejected.json() == {
        "error_code": "MAX_BLOCK_SIZE_EXCEEDED",
        "message": message,
    }
    assert set(mock.state.dbfs) == {"/first.txt"}
    assert mock.state.dbfs["/first.txt"].data == b"x"
    assert mock.state.revision == revision + 1
    assert list(tmp_path.iterdir()) == [tmp_path / "first.txt"]
    assert (tmp_path / "first.txt").read_bytes() == b"x"


def test_dbfs_rejects_parent_segments(client: TestClient) -> None:
    r = client.get("/api/2.0/dbfs/list", params={"path": "/mnt/acme/../secret"})
    assert r.status_code == 400


def test_dbfs_temp_dir_stays_sandboxed(tmp_path) -> None:
    mock = DatabricksMock(
        DatabricksMockConfig(seed=42, dbfs_temp_dir=str(tmp_path / "dbfs"))
    )
    mock.load_bundled_fixture()
    client = TestClient(mock.as_fastapi())
    payload = base64.b64encode(b"ok").decode()
    put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": "/safe.txt", "contents": payload},
    )
    assert put.status_code == 200
    written = list((tmp_path / "dbfs").rglob("*"))
    assert any(p.name == "safe.txt" for p in written)


def test_dbfs_temp_dir_supports_long_filenames(tmp_path) -> None:
    dbfs_root = tmp_path / "dbfs"
    mock = DatabricksMock(DatabricksMockConfig(dbfs_temp_dir=str(dbfs_root)))
    client = TestClient(mock.as_fastapi())
    filename = "x" * 250

    put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": f"/{filename}", "contents": base64.b64encode(b"ok").decode()},
    )

    assert put.status_code == 200
    assert (dbfs_root / filename).read_bytes() == b"ok"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission modes are unsupported")
def test_dbfs_overwrite_preserves_file_permissions(tmp_path) -> None:
    dbfs_root = tmp_path / "dbfs"
    mock = DatabricksMock(DatabricksMockConfig(dbfs_temp_dir=str(dbfs_root)))
    client = TestClient(mock.as_fastapi())
    disk_path = dbfs_root / "existing.txt"

    initial_put = client.post(
        "/api/2.0/dbfs/put",
        json={
            "path": "/existing.txt",
            "contents": base64.b64encode(b"before").decode(),
        },
    )
    assert initial_put.status_code == 200
    disk_path.chmod(0o640)

    overwrite = client.post(
        "/api/2.0/dbfs/put",
        json={
            "path": "/existing.txt",
            "contents": base64.b64encode(b"after").decode(),
        },
    )

    assert overwrite.status_code == 200
    assert disk_path.read_bytes() == b"after"
    assert disk_path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("path", ["/blocked/child.txt", "/blocked/subdir/child.txt"])
def test_dbfs_rejects_file_ancestor_on_disk(tmp_path: Path, path: str) -> None:
    dbfs_root = tmp_path / "dbfs"
    dbfs_root.mkdir()
    (dbfs_root / "blocked").write_bytes(b"parent file")
    mock = DatabricksMock(DatabricksMockConfig(seed=42, dbfs_temp_dir=str(dbfs_root)))
    client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)
    revision = mock.state.revision

    put = client.post(
        "/api/2.0/dbfs/put",
        json={
            "path": path,
            "contents": base64.b64encode(b"new").decode(),
        },
    )

    assert put.status_code == 400
    assert put.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert path not in mock.state.dbfs
    assert mock.state.revision == revision
    read = client.get("/api/2.0/dbfs/read", params={"path": path})
    assert read.status_code == 404
    assert (dbfs_root / "blocked").read_bytes() == b"parent file"


def test_dbfs_put_updates_the_revision_of_the_workspace_it_writes(
    mock: DatabricksMock, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_state = mock.state
    revision = original_state.revision
    decode = base64.b64decode

    def reload_during_upload(data: str, *, validate: bool) -> bytes:
        mock.load_bundled_fixture()
        return decode(data, validate=validate)

    monkeypatch.setattr(dbfs_routes.base64, "b64decode", reload_during_upload)
    path = "/snapshot.txt"
    put = client.post("/api/2.0/dbfs/put", json={"path": path, "contents": "eA=="})

    assert put.status_code == 200
    assert original_state.dbfs[path].data == b"x"
    assert original_state.revision == revision + 1
    assert path not in mock.state.dbfs
    assert mock.state.revision == revision + 1


def test_dbfs_failed_disk_replace_preserves_existing_file(
    tmp_path, monkeypatch
) -> None:
    dbfs_root = tmp_path / "dbfs"
    mock = DatabricksMock(DatabricksMockConfig(seed=42, dbfs_temp_dir=str(dbfs_root)))
    client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)
    path = "/existing.txt"
    disk_path = dbfs_root / "existing.txt"
    old_contents = b"before"

    initial_put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": path, "contents": base64.b64encode(old_contents).decode()},
    )
    assert initial_put.status_code == 200
    revision = mock.state.revision

    def fail_replace(source: str | bytes, destination: str | bytes) -> None:
        raise OSError("simulated disk replace failure")

    monkeypatch.setattr(dbfs_routes.os, "replace", fail_replace)
    failed_put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": path, "contents": base64.b64encode(b"after").decode()},
    )

    assert failed_put.status_code == 500
    assert mock.state.dbfs[path].data == old_contents
    assert mock.state.revision == revision
    assert disk_path.read_bytes() == old_contents
    assert list(dbfs_root.glob(".dbfs-*.tmp")) == []


def test_dbfs_failed_permission_change_cleans_up_temp_file(
    tmp_path, monkeypatch
) -> None:
    dbfs_root = tmp_path / "dbfs"
    mock = DatabricksMock(DatabricksMockConfig(dbfs_temp_dir=str(dbfs_root)))
    client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)
    path = "/existing.txt"
    old_contents = b"before"

    initial_put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": path, "contents": base64.b64encode(old_contents).decode()},
    )
    assert initial_put.status_code == 200
    revision = mock.state.revision

    def fail_chmod(path: str, mode: int) -> None:
        raise PermissionError("simulated chmod failure")

    monkeypatch.setattr(dbfs_routes.os, "chmod", fail_chmod)
    failed_put = client.post(
        "/api/2.0/dbfs/put",
        json={"path": path, "contents": base64.b64encode(b"after").decode()},
    )

    assert failed_put.status_code == 500
    assert mock.state.dbfs[path].data == old_contents
    assert mock.state.revision == revision
    assert (dbfs_root / "existing.txt").read_bytes() == old_contents
    assert list(dbfs_root.glob(".dbfs-*.tmp")) == []

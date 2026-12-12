"""DBFS list/read, put, and add-block stub."""

from __future__ import annotations

import base64
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    resource_visible,
)
from semblance_databricks.config import DatabricksMockConfig
from semblance_databricks.errors import DatabricksError
from semblance_databricks.http import json_object
from semblance_databricks.services.deps import mock_from, stub_unimplemented
from semblance_databricks.state import DatabricksState, DbfsNode


def _normalize(path: str) -> str:
    raw = path.replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    parts: list[str] = []
    for seg in raw.split("/"):
        if seg in {"", "."}:
            continue
        if seg == ".." or ":" in seg:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "Invalid path")
        parts.append(seg)
    return "/" + "/".join(parts) if parts else "/"


def _parent(path: str) -> str:
    if path in {"", "/"}:
        return "/"
    stripped = path.rstrip("/")
    idx = stripped.rfind("/")
    return stripped[:idx] or "/"


def _write_temp(root: str, dbfs_path: str, data: bytes) -> None:
    base = Path(root).resolve()
    rel = dbfs_path.lstrip("/")
    dest = base.joinpath(*rel.split("/")).resolve()
    try:
        dest.relative_to(base)
    except ValueError as exc:
        raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "Invalid path") from exc
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError) as exc:
        raise DatabricksError(
            400, "INVALID_PARAMETER_VALUE", "Parent path is a file"
        ) from exc
    temp_path: Path | None = None
    temp_fd: int | None = None
    try:
        try:
            mode = dest.stat().st_mode
        except FileNotFoundError:
            dest_mode = None
        else:
            if stat.S_ISDIR(mode):
                raise DatabricksError(
                    400, "INVALID_PARAMETER_VALUE", "Destination is a directory"
                )
            dest_mode = stat.S_IMODE(mode)

        for _ in range(100):
            candidate = dest.parent / f".dbfs-{secrets.token_hex(8)}.tmp"
            try:
                temp_fd = os.open(
                    candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                continue
            temp_path = candidate
            break
        if temp_fd is None or temp_path is None:
            raise FileExistsError("Unable to create a temporary DBFS file")

        try:
            temp_file = os.fdopen(temp_fd, "wb")
        except Exception:
            os.close(temp_fd)
            temp_fd = None
            raise
        temp_fd = None
        with temp_file:
            temp_file.write(data)
        if dest_mode is not None:
            os.chmod(temp_path, dest_mode)
        os.replace(temp_path, dest)
        temp_path = None
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _store_file(
    state: DatabricksState, config: DatabricksMockConfig, path: str, raw: str
) -> None:
    """Check capacity, write to disk if configured, and commit the in-memory file."""
    dbfs = state.dbfs
    existing = dbfs.get(path)
    if (existing is not None and existing.is_dir) or any(
        child_path.startswith(path + "/") for child_path in dbfs
    ):
        raise DatabricksError(
            400, "INVALID_PARAMETER_VALUE", "Destination is a directory"
        )
    parent = _parent(path)
    while parent != "/":
        node = dbfs.get(parent)
        if node is not None and not node.is_dir:
            raise DatabricksError(
                400, "INVALID_PARAMETER_VALUE", "Parent path is a file"
            )
        parent = _parent(parent)

    if existing is None and len(dbfs) >= config.dbfs_max_files:
        raise DatabricksError(400, "MAX_BLOCK_SIZE_EXCEEDED", "DBFS file cap")
    old_size = len(existing.data) if existing is not None else 0
    existing_size = sum(len(node.data) for node in dbfs.values())
    available_bytes = config.dbfs_max_bytes - (existing_size - old_size)
    max_encoded_length = 4 * ((max(0, available_bytes) + 2) // 3)
    if len(raw) > max_encoded_length:
        raise DatabricksError(400, "MAX_BLOCK_SIZE_EXCEEDED", "DBFS size cap")
    padding = len(raw) - len(raw.rstrip("="))
    decoded_size_upper_bound = max(0, (len(raw) // 4) * 3 - min(padding, 2))
    if decoded_size_upper_bound > available_bytes:
        raise DatabricksError(400, "MAX_BLOCK_SIZE_EXCEEDED", "DBFS size cap")
    try:
        content = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise DatabricksError(
            400, "INVALID_PARAMETER_VALUE", "contents must be base64"
        ) from exc
    total = existing_size - old_size + len(content)
    if total > config.dbfs_max_bytes:
        raise DatabricksError(400, "MAX_BLOCK_SIZE_EXCEEDED", "DBFS size cap")
    if config.dbfs_temp_dir:
        _write_temp(config.dbfs_temp_dir, path, content)
    dbfs[path] = DbfsNode(path=path, is_dir=False, data=content)
    state.bump()


def create_dbfs_router() -> APIRouter:
    router = APIRouter(route_class=SecurityRoute)

    @router.get("/api/2.0/dbfs/list")
    def list_dbfs(request: Request, path: str | None = None) -> dict[str, Any]:
        mock = mock_from(request)
        if not path:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "path required")
        prefix = _normalize(path)
        authorize_resource(
            request, {"resource_kind": "dbfs", "path": prefix, "is_dir": True}
        )
        dbfs = mock.state.dbfs.copy()
        files: list[dict[str, Any]] = []
        for node in dbfs.values():
            parent = _parent(node.path)
            if parent == prefix:
                if node.path == prefix or not resource_visible(
                    request,
                    {"resource_kind": "dbfs", "path": node.path, "is_dir": node.is_dir},
                ):
                    continue
                files.append(
                    {
                        "path": node.path,
                        "is_dir": node.is_dir,
                        "file_size": 0 if node.is_dir else len(node.data),
                    }
                )
        if prefix not in dbfs and not files:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Path not found")
        return {"files": files}

    @router.get("/api/2.0/dbfs/read")
    def read_dbfs(
        request: Request,
        path: str | None = None,
        offset: int = 0,
        length: int = 1048576,
    ) -> dict[str, Any]:
        mock = mock_from(request)
        if not path:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "path required")
        node = mock.state.dbfs.get(_normalize(path))
        if node is None or node.is_dir:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "File not found")
        authorize_resource(
            request, {"resource_kind": "dbfs", "path": node.path, "is_dir": False}
        )
        if offset < 0 or length < 0:
            raise DatabricksError(
                400, "INVALID_PARAMETER_VALUE", "offset and length must be >= 0"
            )
        data = node.data[offset : offset + length]
        return {
            "bytes_read": len(data),
            "data": base64.b64encode(data).decode(),
        }

    @router.post("/api/2.0/dbfs/add-block")
    async def add_block(request: Request) -> dict[str, Any]:
        stub_unimplemented(request, "dbfs/add-block")
        return {}

    @router.post("/api/2.0/dbfs/put")
    async def put_file(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        path = _normalize(str(body.get("path", "")))
        if not path or path == "/":
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "path required")
        authorize_resource(
            request,
            {"resource_kind": "dbfs", "path": path, "is_dir": False},
            fields=tuple(body),
        )
        raw = str(body.get("contents", ""))

        def write_file() -> None:
            with mock._dbfs_write_lock:
                _store_file(mock.state, mock.config, path, raw)

        await run_in_threadpool(write_file)
        return {}

    return router

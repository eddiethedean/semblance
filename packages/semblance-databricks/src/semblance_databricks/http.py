"""Shared request parsing for Databricks REST handlers."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request

from semblance_databricks.errors import DatabricksError


async def json_object(
    request: Request, max_bytes: int = 8 * 1024 * 1024
) -> dict[str, Any]:
    """Read a bounded JSON object from a Databricks REST request."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")

    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise DatabricksError(
            415,
            "INVALID_PARAMETER_VALUE",
            "Content-Type must be application/json",
        )

    declared_length = request.headers.get("content-length", "")
    if declared_length.isascii() and declared_length.isdecimal():
        normalized_length = declared_length.lstrip("0") or "0"
        limit = str(max_bytes)
        if len(normalized_length) > len(limit) or (
            len(normalized_length) == len(limit) and normalized_length > limit
        ):
            raise DatabricksError(
                413, "INVALID_PARAMETER_VALUE", "Request body too large"
            )

    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > max_bytes:
            raise DatabricksError(
                413, "INVALID_PARAMETER_VALUE", "Request body too large"
            )
        raw.extend(chunk)
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        # The decoder also raises a plain ValueError for integers over the digit limit.
        raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "Invalid JSON") from exc
    if not isinstance(body, dict):
        raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "JSON object required")
    return body


def require_int(value: Any, default: int, name: str) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DatabricksError(
            400, "INVALID_PARAMETER_VALUE", f"{name} must be an integer"
        ) from exc

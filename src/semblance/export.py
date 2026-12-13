"""Export OpenAPI and sample responses for frontend integration."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator, Mapping
from copy import deepcopy
from http.cookies import SimpleCookie
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI
from starlette.routing import compile_path

from semblance._request_samples import RequestSample, fixture_name, prepare_sample
from semblance._routing import sampling_response
from semblance.testing import test_client

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


_METHODS = {"get", "post", "put", "patch", "delete"}
_MISSING = object()


def _get_routes(app: FastAPI) -> list[tuple[str, str, str]]:
    """Return (path, method, route_id) for directly registered API routes."""
    return [
        (route.path, method, fixture_name(route.path, method).removesuffix(".json"))
        for route in app.routes
        if hasattr(route, "path") and hasattr(route, "methods")
        for method in route.methods - {"HEAD", "OPTIONS"}
    ]


def _operations(
    schema: dict[str, Any],
    *,
    excluded: frozenset[str] = frozenset(),
) -> Iterator[tuple[str, str, dict[str, Any], list[dict[str, Any]]]]:
    for path, item in schema.get("paths", {}).items():
        for method, operation in item.items():
            if method in _METHODS and f"{method.upper()} {path}" not in excluded:
                yield path, method.upper(), operation, item.get("parameters", [])


def _deref(node: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    visited: set[str] = set()
    while (ref := node.get("$ref")) and ref.startswith("#/") and ref not in visited:
        visited.add(ref)
        target = document
        for part in ref[2:].split("/"):
            target = target.get(part.replace("~1", "/").replace("~0", "~"), {})
        node = target
    return node


def _example(node: dict[str, Any], document: dict[str, Any]) -> Any:
    if "example" in node:
        return node["example"]
    examples = node.get("examples", {})
    if isinstance(examples, Mapping):
        for pointer in examples.values():
            candidate = _deref(pointer, document)
            if "value" in candidate:
                return candidate["value"]
    elif isinstance(examples, list) and examples:
        return examples[0]
    return _MISSING


def _minimal_body(
    schema: dict[str, Any],
    document: dict[str, Any],
    ancestors: frozenset[int] = frozenset(),
) -> Any:
    schema = _deref(schema, document)
    if id(schema) in ancestors:
        return _MISSING
    sample = _example(schema, document)
    if sample is not _MISSING:
        return sample
    if schema.get("type") != "object":
        return schema.get("default", _MISSING)
    body = {}
    for name in schema.get("required", ()):
        value = _minimal_body(
            schema.get("properties", {}).get(name, {}),
            document,
            ancestors | {id(schema)},
        )
        if value is _MISSING:
            return _MISSING
        body[name] = value
    return body


def _resolve_sample(
    document: dict[str, Any],
    path: str,
    operation: dict[str, Any],
    parameters: list[dict[str, Any]],
    supplied: RequestSample,
    *,
    legacy: bool,
    method: str,
) -> RequestSample:
    headers = {key.lower(): value for key, value in supplied.get("headers", {}).items()}
    sample: RequestSample = {
        "path": dict(supplied.get("path", {})),
        "query": dict(supplied.get("query", {})),
        "headers": headers,
    }
    if "json" in supplied:
        sample["json"] = supplied["json"]
    cookie_header = headers.get("cookie", "")
    cookies: SimpleCookie = SimpleCookie(
        cookie_header if isinstance(cookie_header, str) else "; ".join(cookie_header)
    )
    fields = {}
    for reference in [*parameters, *operation.get("parameters", [])]:
        param = _deref(reference, document)
        if "in" in param and "name" in param:
            fields[param["in"], param["name"]] = param
    for (where, name), param in fields.items():
        if where == "header":
            name = name.lower()
        values = {
            "path": sample["path"],
            "query": sample["query"],
            "header": headers,
            "cookie": cookies,
        }.get(where)
        if values is None or name in values:
            continue
        schema = _deref(param.get("schema", {}), document)
        candidate = _example(param, document)
        if candidate is _MISSING:
            candidate = _example(schema, document)
        if candidate is not _MISSING:
            if where == "header" and isinstance(candidate, list):
                values[name] = [str(value) for value in candidate]
            else:
                values[name] = (
                    str(candidate) if where in {"header", "cookie"} else candidate
                )
        elif "default" in schema:
            if where == "path":
                values[name] = schema["default"]
        elif not legacy and param.get("required"):
            raise ValueError(f"missing {where} parameter {name!r}")
    if cookies:
        headers["cookie"] = "; ".join(
            morsel.OutputString() for morsel in cookies.values()
        )
    if legacy:
        for name in compile_path(path)[2]:
            sample["path"].setdefault(name, "1")
    if "json" not in sample:
        body = _deref(operation.get("requestBody", {}), document)
        media = body.get("content", {}).get("application/json", {})
        schema = _deref(media.get("schema", {}), document)
        candidate = _example(media, document)
        if candidate is _MISSING:
            candidate = _example(schema, document)
        if candidate is _MISSING:
            if legacy and method in {"POST", "PUT", "PATCH"}:
                candidate = {}
            elif not legacy and body.get("required"):
                candidate = _minimal_body(schema, document)
                if candidate is _MISSING:
                    raise ValueError("missing request body")
        if candidate is not _MISSING:
            sample["json"] = candidate
    return sample


def _sample_response(
    client: TestClient,
    schema: dict[str, Any],
    path: str,
    method: str,
    operation: dict[str, Any],
    parameters: list[dict[str, Any]],
    requests: Mapping[str, RequestSample] | None,
    inferred: set[str],
) -> tuple[int, Any]:
    key = f"{method} {path}"
    legacy = requests is None and key not in inferred
    request = _resolve_sample(
        schema,
        path,
        operation,
        parameters,
        (requests or {}).get(key, {}),
        legacy=legacy,
        method=method,
    )
    wire = prepare_sample(path, request)
    token = sampling_response.set(True)
    try:
        response = client.request(method, wire.url, **wire.kwargs())
    finally:
        sampling_response.reset(token)
    if not 200 <= response.status_code < 300 or response.status_code == 204:
        return response.status_code, _MISSING
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, _MISSING


def export_openapi(app: FastAPI, include_examples: bool = False) -> dict[str, Any]:
    """Export an OpenAPI schema, optionally adding the successful sampled responses."""
    schema = cast(dict[str, Any], app.openapi())
    if not include_examples:
        return schema
    schema = deepcopy(schema)
    inferred: set[str] = getattr(app.state, "_semblance_inferred", set())
    native = frozenset(getattr(app.state, "_semblance_native", ()))
    with test_client(app, raise_server_exceptions=False) as client:
        for path, method, operation, parameters in _operations(schema, excluded=native):
            try:
                status, payload = _sample_response(
                    client, schema, path, method, operation, parameters, None, inferred
                )
            except ValueError:
                continue
            responses = operation.setdefault("responses", {})
            if payload is not _MISSING:
                content = responses.setdefault(
                    str(status), {"description": "Successful response"}
                )
                content.setdefault("content", {}).setdefault("application/json", {})[
                    "example"
                ] = payload
            elif method == "DELETE" and status == 204:
                responses.setdefault("204", {"description": "No Content"})
    return schema


def _validate_requests(
    requests: Mapping[str, RequestSample] | None, operations: set[str]
) -> None:
    if requests is None:
        return
    if not isinstance(requests, Mapping):
        raise ValueError("request samples must be an object keyed by METHOD /path")
    for key, sample in requests.items():
        if key not in operations:
            raise ValueError(
                f"unknown fixture operation {key!r}; use the path from OpenAPI"
            )
        if not isinstance(sample, Mapping) or set(sample) - {
            "path",
            "query",
            "headers",
            "json",
        }:
            raise ValueError(
                f"{key}: use path, query, headers, or json in the request sample"
            )
        for section in ("path", "query", "headers"):
            data = sample.get(section, {})
            if not isinstance(data, Mapping) or not all(
                isinstance(name, str) for name in data
            ):
                raise ValueError(f"{key}: {section} must map wire names to values")
        if not all(
            isinstance(value, str)
            or isinstance(value, list)
            and all(isinstance(item, str) for item in value)
            for value in sample.get("headers", {}).values()
        ):
            raise ValueError(
                f"{key}: header values must be strings or lists of strings"
            )


def export_fixtures(
    app: FastAPI,
    output_path: str | Path,
    *,
    requests: Mapping[str, RequestSample] | None = None,
) -> None:
    """Write successful JSON responses and openapi.json using optional wire requests."""
    schema = cast(dict[str, Any], app.openapi())
    native = frozenset(getattr(app.state, "_semblance_native", ()))
    operations = list(_operations(schema, excluded=native))
    _validate_requests(
        requests, {f"{method} {path}" for path, method, _, _ in operations}
    )
    filenames: dict[str, str] = {}
    for path, method, _, _ in operations:
        filename = fixture_name(path, method).casefold()
        if filename in filenames:
            raise ValueError(
                f"fixture filename collision for {filenames[filename]} and {method} {path}"
            )
        filenames[filename] = f"{method} {path}"

    output_dir = Path(output_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    inferred: set[str] = getattr(app.state, "_semblance_inferred", set())
    with test_client(app, raise_server_exceptions=False) as client:
        for path, method, operation, parameters in operations:
            output = output_dir / fixture_name(path, method)
            try:
                status, payload = _sample_response(
                    client,
                    schema,
                    path,
                    method,
                    operation,
                    parameters,
                    requests,
                    inferred,
                )
                if not 200 <= status < 300:
                    print(f"{method} {path}: HTTP {status}", file=sys.stderr)
                if method == "DELETE" and status == 204:
                    payload = {"status": 204}
            except ValueError as exc:
                print(f"{method} {path}: {exc}", file=sys.stderr)
                payload = _MISSING
            if payload is _MISSING:
                output.unlink(missing_ok=True)
            else:
                output.write_text(json.dumps(payload, indent=2))

    (output_dir / "openapi.json").write_text(json.dumps(schema, indent=2))

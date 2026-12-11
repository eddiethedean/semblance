"""Wire-format requests shared by export and property testing."""

import json
import re
from dataclasses import dataclass
from typing import Any, TypedDict
from urllib.parse import quote, urlencode

from fastapi.encoders import jsonable_encoder
from starlette.routing import compile_path


class RequestSample(TypedDict, total=False):
    """Values for an HTTP request, keyed by their wire names."""

    path: dict[str, Any]
    query: dict[str, Any]
    headers: dict[str, str]
    json: Any


def _on_wire(value: Any) -> Any:
    if isinstance(value, (tuple, list)):
        return [_on_wire(item) for item in value]
    if isinstance(value, bool):
        return "true" if value else "false"
    return jsonable_encoder(value)


@dataclass(frozen=True)
class SampleRequest:
    url: str
    headers: dict[str, str]
    content: str | None

    def kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if self.headers:
            kwargs["headers"] = self.headers
        if self.content is not None:
            kwargs["content"] = self.content.encode()
        return kwargs


def prepare_sample(template: str, sample: RequestSample) -> SampleRequest:
    _, path, converters = compile_path(template)
    for name in converters:
        value = sample.get("path", {}).get(name)
        if value is None:
            raise ValueError(f"missing path parameter {name!r}")
        path = path.replace("{" + name + "}", quote(str(_on_wire(value)), safe=""))
    query = urlencode(
        {
            name: _on_wire(value)
            for name, value in sample.get("query", {}).items()
            if value is not None
        },
        doseq=True,
    )
    headers = {key.lower(): value for key, value in sample.get("headers", {}).items()}
    content = None
    if "json" in sample:
        content = json.dumps(jsonable_encoder(sample["json"]), allow_nan=False)
        headers.setdefault("content-type", "application/json")
    return SampleRequest(f"{path}?{query}" if query else path, headers, content)


def fixture_name(path: str, method: str) -> str:
    route_id = re.sub(r"[{}]", "", path.strip("/").replace("/", "_").replace("\\", "_"))
    return f"{route_id or 'root'}_{method}.json"

"""
Property-based testing helpers for Semblance APIs.

Generate Hypothesis strategies from input models and run endpoint tests
that validate responses against output schemas and optional invariants.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from fractions import Fraction
from functools import reduce
from importlib import import_module
from math import ceil, floor, isfinite
from operator import or_
from shlex import join as shell_join
from sys import float_info
from types import UnionType
from typing import Annotated, Any, Protocol, Union, cast, get_args, get_origin

from fastapi.encoders import jsonable_encoder
from pydantic import AllowInfNan, BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from starlette.routing import compile_path

from semblance._request_samples import HeaderValue, RequestSample, prepare_sample
from semblance._route_signature import model_type
from semblance._routing import dependency_graph
from semblance.api import EndpointSpec

try:
    from hypothesis import given
    from hypothesis import strategies as st
except ImportError as e:
    raise ImportError(
        "Property-based testing requires hypothesis. Install with: pip install semblance[dev]"
    ) from e


def _parse_path_params(path: str) -> list[str]:
    """Extract path param names from template, e.g. '/users/{id}' -> ['id']."""
    return re.findall(r"\{(\w+)\}", path)


def _get_bare_annotation(annotation: type) -> type:
    """Strip Annotated and Union to get a concrete type for strategy generation."""
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated and args:
        return _get_bare_annotation(args[0])
    if origin is type(None) or (origin is not None and "Union" in str(origin)) and args:
        for a in args:
            if a is type(None):
                continue
            return _get_bare_annotation(a)
    return annotation


def _strategy_for_annotation(annotation: type) -> st.SearchStrategy[Any]:
    """Build a Hypothesis strategy for a single field annotation."""
    bare = _get_bare_annotation(annotation)
    if bare is type(None):
        return st.none()
    try:
        if isinstance(bare, type) and issubclass(bare, BaseModel):
            return strategy_for_input_model(bare)
    except TypeError:
        pass
    if bare is str:
        return st.text()
    if bare is int:
        return st.integers()
    if bare is float:
        return st.floats(allow_nan=False)
    if bare is bool:
        return st.booleans()
    try:
        return st.from_type(bare)
    except Exception:
        return st.none()


def strategy_for_input_model(
    model: type[BaseModel],
    path_template: str | None = None,
) -> st.SearchStrategy[BaseModel]:
    """
    Build a Hypothesis strategy that generates instances of the input model.

    Use for GET (query) or POST/PUT/PATCH (body) input. If path_template is
    given (e.g. '/users/{id}'), path param names are inferred; the strategy
    still generates full model instances (path params can be passed separately
    when building the request).
    """
    strategies: dict[str, st.SearchStrategy[Any]] = {}
    for name, field in model.model_fields.items():
        ann = field.annotation
        if ann is not None:
            strategies[name] = _strategy_for_annotation(cast(type, ann))
        else:
            strategies[name] = st.none()
    return st.builds(model, **strategies)


class _ResponseProtocol(Protocol):
    """Minimal response interface (e.g. Starlette Response)."""

    @property
    def status_code(self) -> int: ...
    @property
    def text(self) -> str: ...
    def json(self) -> object: ...


class _HTTPClientProtocol(Protocol):
    """Protocol for an HTTP client used by test_endpoint (e.g. Starlette TestClient)."""

    def get(self, url: str) -> _ResponseProtocol: ...
    def request(
        self, method: str, url: str, json: object = None
    ) -> _ResponseProtocol: ...
    def delete(self, url: str) -> _ResponseProtocol: ...


def _repro_curl(
    method: str,
    url: str,
    body: object | None,
) -> str:
    """Build a curl command that reproduces the request."""
    method = method.upper()
    # Escape single quotes in URL for shell
    url_safe = url.replace("'", "'\"'\"'")
    if method == "GET":
        return f"curl -X GET '{url_safe}'"
    if body is not None:
        body_str = json.dumps(body) if not isinstance(body, str) else body
        body_escaped = body_str.replace("'", "'\"'\"'")
        return f"curl -X {method} '{url_safe}' -H 'Content-Type: application/json' -d '{body_escaped}'"
    return f"curl -X {method} '{url_safe}'"


def _repro_python(
    method: str,
    path: str,
    path_params: dict[str, str],
    body: object | None,
) -> str:
    """Build a short Python snippet that reproduces the request."""
    method = method.upper()
    url = path
    for k, v in path_params.items():
        url = url.replace("{" + k + "}", str(v))
    if method == "GET":
        params = json.dumps(body) if body else "{}"
        return f'client.get("{url}", params={params})'
    if method == "DELETE":
        return f'client.delete("{url}")'
    if body is not None:
        return f'client.request("{method}", "{url}", json={json.dumps(body)})'
    return f'client.request("{method}", "{url}")'


def _numeric_multiples(schema: dict[str, Any]) -> st.SearchStrategy[int | float]:
    step = abs(Fraction(str(schema["multipleOf"])))
    integers = schema["type"] == "integer"
    if integers:
        step = Fraction(step.numerator)
    bounds = {
        key: Fraction(str(schema[key])) / step
        for key in ("minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum")
        if key in schema
    }
    lower, upper = [], []
    if "minimum" in bounds:
        lower.append(ceil(bounds["minimum"]))
    if "exclusiveMinimum" in bounds:
        lower.append(floor(bounds["exclusiveMinimum"]) + 1)
    if "maximum" in bounds:
        upper.append(floor(bounds["maximum"]))
    if "exclusiveMaximum" in bounds:
        upper.append(ceil(bounds["exclusiveMaximum"]) - 1)
    if not integers:
        max_index = floor(Fraction(float_info.max) / step)
        lower.append(-max_index)
        upper.append(max_index)
    indices = st.integers(
        min_value=max(lower, default=None), max_value=min(upper, default=None)
    )
    if integers:
        return indices.map(lambda index: index * step.numerator)
    return indices.map(lambda index: float(index * step))


def _wire_value(annotation: Any, *, zone: str | None = None) -> st.SearchStrategy[Any]:
    model = model_type(annotation)
    if model is not None:
        return _wire_model(model)
    adapter: TypeAdapter[Any] = TypeAdapter(annotation)
    schema = adapter.json_schema()

    def matches_field(value: Any) -> bool:
        try:
            adapter.validate_python(value)
        except ValidationError:
            return False
        return True

    if (pattern := schema.get("pattern")) is not None:
        # Python and Pydantic can differ on matches such as '$' before a newline.
        return st.from_regex(pattern).filter(matches_field)
    bare = (
        get_args(annotation)[0] if get_origin(annotation) is Annotated else annotation
    )
    if zone == "headers" and get_origin(bare) is list:
        return st.lists(
            _wire_value(get_args(bare)[0], zone=zone),
            min_size=schema.get("minItems", 0),
            max_size=schema.get("maxItems"),
        )
    if (
        zone in {"headers", "cookies"}
        and schema.get("type") == "string"
        and (
            schema.get("format") == "binary"
            or schema.keys() <= {"type", "minLength", "maxLength"}
        )
    ):
        return st.text(
            alphabet=st.characters(min_codepoint=33, max_codepoint=126),
            min_size=schema.get("minLength", 0),
            max_size=schema.get("maxLength"),
        )
    if (
        zone is not None
        and schema.get("type") in {"integer", "number"}
        and "multipleOf" in schema
    ):
        return _numeric_multiples(schema).filter(matches_field)
    strategy = st.from_type(annotation)
    if zone is not None and bare is float and get_origin(annotation) is Annotated:
        if AllowInfNan(allow_inf_nan=False) in get_args(annotation)[1:]:
            strategy = strategy.filter(isfinite)
    return strategy.map(jsonable_encoder)


def _wire_parameter(field: FieldInfo, *, zone: str) -> st.SearchStrategy[Any]:
    # Remove None before applying constraints such as bounds or length.
    # Optional parameters can be omitted by the enclosing dictionary.
    annotation: Any = field.annotation
    if get_origin(annotation) in (UnionType, Union):
        members = get_args(annotation)
        if type(None) in members:
            annotation = reduce(
                or_, (member for member in members if member is not type(None))
            )
    if field.metadata:
        annotation = Annotated[annotation, *field.metadata]

    strategy = _wire_value(annotation, zone=zone).filter(
        lambda value: value is not None
    )
    if zone in {"headers", "cookies"}:

        def printable(value: Any) -> bool:
            values = (
                value
                if zone == "headers" and isinstance(value, (list, tuple))
                else (value,)
            )
            return all(" " <= char <= "~" for item in values for char in str(item))

        strategy = strategy.filter(printable)
    if zone in {"headers", "query"} and field.is_required():
        # Repeated parameters omit the key when their sequence is empty.
        strategy = strategy.filter(
            lambda value: not isinstance(value, (list, tuple)) or bool(value)
        )
    return strategy


def _wire_model(model: type[BaseModel]) -> st.SearchStrategy[dict[str, Any]]:
    required: dict[str, st.SearchStrategy[Any]] = {}
    optional: dict[str, st.SearchStrategy[Any]] = {}
    for name, field in model.model_fields.items():
        alias = (
            field.validation_alias
            if isinstance(field.validation_alias, str)
            else field.alias or name
        )
        (required if field.is_required() else optional)[alias] = _wire_value(
            field.rebuild_annotation()
        )
    return st.fixed_dictionaries(required, optional=optional)


def _strategy_for_spec(spec: EndpointSpec) -> st.SearchStrategy[RequestSample]:
    binding = spec._binding
    if binding is None:
        raise TypeError("get the endpoint spec from SemblanceAPI.get_spec()")
    method = spec.methods[0]
    _, _, convertors = compile_path(spec.path)
    required: dict[str, dict[str, st.SearchStrategy[Any]]] = {
        zone: {} for zone in ("path", "query", "headers", "cookies")
    }
    optional: dict[str, dict[str, st.SearchStrategy[Any]]] = {
        zone: {} for zone in required
    }
    body_strategy: st.SearchStrategy[Any] | None = None
    body_required = False

    for node in dependency_graph(binding.graph):
        for zone, fields in (
            ("path", node.path_params),
            ("query", node.query_params),
            ("headers", node.header_params),
            ("cookies", node.cookie_params),
        ):
            for field in fields:
                info = field.field_info
                model = model_type(info.annotation)
                if zone == "query" and model is not None:
                    for name, child in model.model_fields.items():
                        bucket = required if child.is_required() else optional
                        bucket[zone].setdefault(
                            child.alias or name, _wire_parameter(child, zone=zone)
                        )
                    continue
                strategy = _wire_parameter(info, zone=zone)
                alias = field.alias
                if zone == "path":
                    pattern = re.compile(convertors[alias].regex)

                    def accepted(
                        value: Any, pattern: re.Pattern[str] = pattern
                    ) -> bool:
                        return str(value) not in {".", ".."} and (
                            pattern.fullmatch(str(value)) is not None
                        )

                    strategy = strategy.filter(accepted)
                bucket = required if info.is_required() else optional
                bucket[zone].setdefault(alias, strategy)
        for field in node.body_params:
            if body_strategy is not None:
                continue
            info = field.field_info
            body_required = info.is_required()
            body_strategy = _wire_value(info.rebuild_annotation())
            if getattr(info, "embed", False):
                body_strategy = st.fixed_dictionaries({field.alias: body_strategy})

    if not binding.inferred:
        for name, convertor in convertors.items():
            if name in required["path"]:
                continue
            field_info = spec.input_model.model_fields.get(name)
            if field_info is not None:
                required["path"][name] = _wire_parameter(field_info, zone="path")
            else:
                required["path"][name] = st.from_regex(
                    convertor.regex, fullmatch=True
                ).filter(lambda value: value not in {"", ".", ".."})

    @st.composite
    def sample(draw: st.DrawFn) -> RequestSample:
        path = draw(st.fixed_dictionaries(required["path"], optional=optional["path"]))
        query = draw(
            st.fixed_dictionaries(required["query"], optional=optional["query"])
        )
        if not binding.inferred:
            query = {name: value for name, value in query.items() if name not in path}
        header_values = draw(
            st.fixed_dictionaries(required["headers"], optional=optional["headers"])
        )
        headers: dict[str, HeaderValue] = {
            name: [str(item) for item in value]
            if isinstance(value, (list, tuple))
            else str(value)
            for name, value in header_values.items()
            if value is not None
        }
        cookies = draw(
            st.fixed_dictionaries(required["cookies"], optional=optional["cookies"])
        )
        if cookies:
            headers["cookie"] = "; ".join(
                f"{name}={value}" for name, value in cookies.items()
            )
        result: RequestSample = {"path": path, "query": query, "headers": headers}
        if body_strategy is not None and (body_required or draw(st.booleans())):
            payload = draw(body_strategy)
            if (
                not binding.inferred
                and method == "DELETE"
                and isinstance(payload, dict)
            ):
                payload = {
                    key: value for key, value in payload.items() if key not in path
                }
            result["json"] = payload
        return result

    return sample()


def _test_spec(
    client: _HTTPClientProtocol,
    spec: EndpointSpec,
    strategy: st.SearchStrategy[RequestSample] | None,
    validate_response: bool,
    invariants: tuple[Callable[..., bool], ...],
) -> None:
    validator = None
    if validate_response and spec.response_model is not None:
        try:
            jsonschema = import_module("jsonschema")
        except ImportError as exc:
            raise ImportError(
                "Property tests against an endpoint spec require jsonschema"
            ) from exc
        adapter: TypeAdapter[Any] = TypeAdapter(spec.response_model)
        validator = jsonschema.Draft202012Validator(
            adapter.json_schema(mode="serialization")
        )
    method = spec.methods[0]

    @given(strategy if strategy is not None else _strategy_for_spec(spec))
    def _run(sample: RequestSample) -> None:
        request = prepare_sample(spec.path, sample)
        response = client.request(method, request.url, **request.kwargs())
        try:
            assert response.status_code == spec.status_code, (
                f"expected {spec.status_code}, got {response.status_code}: {response.text}"
            )
            if spec.status_code == 204:
                assert not getattr(response, "content", response.text), (
                    "204 has a response body"
                )
                return
            try:
                payload = response.json()
            except ValueError as exc:
                raise AssertionError("expected a JSON response") from exc
            if validator is not None:
                errors = list(validator.iter_errors(payload))
                assert not errors, errors[0].message
            for invariant in invariants:
                assert invariant(sample, payload), f"Invariant failed: {invariant}"
        except AssertionError as exc:
            command = ["curl", "-X", method, request.url]
            for name, value in request.header_items():
                command.extend(["-H", f"{name}: {value}" if value else f"{name};"])
            if request.content is not None:
                command.extend(["--data-binary", request.content])
            args = ", ".join(
                f"{name}={value!r}" for name, value in request.kwargs().items()
            )
            snippet = f"client.request({method!r}, {request.url!r}{', ' if args else ''}{args})"
            raise AssertionError(
                f"{exc}\n\nReproduce with curl:\n  {shell_join(command)}\n\nOr Python:\n  {snippet}"
            ) from exc

    _run()


def test_endpoint(
    client: _HTTPClientProtocol,
    method: str | None = None,
    path: str | None = None,
    input_strategy: st.SearchStrategy[Any] | None = None,
    output_model: type | None = None,
    path_params: dict[str, str] | None = None,
    validate_response: bool = True,
    invariants: tuple[Callable[..., bool], ...] = (),
    *,
    spec: EndpointSpec | None = None,
) -> None:
    """
    Run a property-based test: draw input from input_strategy, call the
    endpoint, assert status and that response conforms to output_model.
    With spec=, the helper uses the route's wire inputs and declared success
    contract. An optional input_strategy then produces RequestSample mappings.
    Optional invariants receive the input and the decoded response.
    """
    if spec is not None:
        if any(
            value is not None for value in (method, path, output_model, path_params)
        ):
            raise TypeError(
                "use spec= or the model-based method, path, and output options"
            )
        _test_spec(client, spec, input_strategy, validate_response, invariants)
        return
    if method is None or path is None or input_strategy is None or output_model is None:
        raise TypeError(
            "provide spec= or method, path, input_strategy, and output_model"
        )
    route_method, route_path, response_model = method, path, output_model
    path_params = path_params or {}
    path_params_from_template = {
        k: (path_params.get(k) or "placeholder") for k in _parse_path_params(path)
    }

    @given(input_strategy)
    def _run(input_instance: BaseModel) -> None:
        data = input_instance.model_dump()
        url = route_path
        for key, val in path_params_from_template.items():
            url = url.replace("{" + key + "}", str(val))
        if route_method.upper() == "GET":
            from urllib.parse import urlencode

            query = urlencode(data)
            url = f"{url}?{query}" if query else url
            r = client.get(url)
        elif route_method.upper() in ("POST", "PUT", "PATCH"):
            r = client.request(route_method.upper(), url, json=data)
        elif route_method.upper() == "DELETE":
            r = client.delete(url)
        else:
            raise ValueError(f"Unsupported method {route_method}")
        try:
            assert r.status_code in (200, 201, 204), (r.status_code, r.text)
            if r.status_code == 204:
                return
            body = r.json()
            if validate_response:
                adapter: TypeAdapter[Any] = TypeAdapter(response_model)
                adapter.validate_python(body)
            for inv in invariants:
                assert inv(input_instance, body), f"Invariant failed: {inv}"
        except AssertionError as err:
            # Use mode='json' so dates/datetimes are JSON-serializable in repro snippets
            data_serializable = (
                input_instance.model_dump(mode="json")
                if hasattr(input_instance, "model_dump")
                else data
            )
            curl_s = _repro_curl(
                route_method.upper(),
                url,
                data_serializable if route_method.upper() != "GET" else None,
            )
            py_s = _repro_python(
                route_method.upper(),
                route_path,
                path_params_from_template,
                data_serializable,
            )
            raise AssertionError(
                f"{err}\n\nReproduce with curl:\n  {curl_s}\n\nOr Python:\n  {py_s}"
            ) from err

    _run()

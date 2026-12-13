"""Stored definitions for generated endpoints."""

from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any, TypedDict

from pydantic import BaseModel

from semblance._route_signature import RouteBinding
from semblance.errors import ErrorCase, ScenarioStep
from semblance.oauth import OAuthEngine
from semblance.pagination import PageTable


class _Omitted(Enum):
    option = "omitted"


_OMITTED = _Omitted.option


class EndpointOptions(TypedDict, total=False):
    """Optional settings forwarded by the public decorators."""

    list_count: int | str | None
    seed_from: str | None
    error_rate: float
    error_codes: list[int] | None
    latency_ms: float
    jitter_ms: float
    filter_by: str | None
    rate_limit: float | None
    summary: str | None
    description: str | None
    tags: list[str] | None
    bearer_tokens: Sequence[str] | None
    errors: Sequence[ErrorCase] | None
    scenario: Sequence[ScenarioStep] | None
    page_table: PageTable | None
    oauth: OAuthEngine | None


def _normalize_bearer_tokens(tokens: Sequence[str] | None) -> tuple[str, ...] | None:
    """Coerce an allow-list to str tokens. Empty or None means the route is open."""
    if not tokens:
        return None
    normalized: list[str] = []
    for token in tokens:
        if isinstance(token, bytes):
            normalized.append(token.decode("utf-8"))
        else:
            normalized.append(str(token))
    return tuple(normalized)


class EndpointSpec:
    """Stored spec for a single endpoint."""

    __slots__ = (
        "path",
        "methods",
        "input_model",
        "output_annotation",
        "handler",
        "list_count",
        "seed_from",
        "error_rate",
        "error_codes",
        "latency_ms",
        "jitter_ms",
        "filter_by",
        "rate_limit",
        "summary",
        "description",
        "tags",
        "bearer_tokens",
        "oauth",
        "errors",
        "scenario",
        "page_table",
        "status_code",
        "response_model",
        "_binding",
        "_legacy_models",
    )

    def __init__(
        self,
        path: str,
        methods: list[str],
        input_model: type[BaseModel],
        output_annotation: type | None,
        handler: Callable[..., Any],
        list_count: int | str | None = None,
        seed_from: str | None = None,
        error_rate: float = 0,
        error_codes: list[int] | None = None,
        latency_ms: float = 0,
        jitter_ms: float = 0,
        filter_by: str | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
        *,
        status_code: int | None = None,
        binding: RouteBinding | None = None,
        legacy_models: bool = True,
    ):
        self.path = path
        self.methods = methods
        self.input_model = input_model
        self.output_annotation = output_annotation
        self.status_code = (
            status_code
            if status_code is not None
            else (204 if output_annotation is None and methods == ["DELETE"] else 200)
        )
        self.response_model: Any = (
            output_annotation if self.status_code != 204 else None
        )
        self._binding = binding
        self._legacy_models = legacy_models
        self.handler = handler
        self.list_count = list_count
        self.seed_from = seed_from
        self.error_rate = error_rate
        self.error_codes = error_codes or [404, 500]
        self.latency_ms = latency_ms
        self.jitter_ms = jitter_ms
        self.filter_by = filter_by
        self.rate_limit = rate_limit
        self.summary = summary
        self.description = description
        self.tags = tags
        self.bearer_tokens = _normalize_bearer_tokens(bearer_tokens)
        self.oauth = oauth
        self.errors = None if errors is None else tuple(errors)
        self.scenario = None if scenario is None else tuple(scenario)
        self.page_table = page_table

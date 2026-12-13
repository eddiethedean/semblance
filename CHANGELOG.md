# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.13.0] - 2026-12-13

### Added

- Infer requests and generated responses from typed route signatures. Accept
  FastAPI dependencies, response model overrides, and declared success statuses.
- Reuse scoped OAuth guards and named security-profile policies on simulated
  and native FastAPI routes.
- Export fixtures with wire request samples and run property tests against a
  route spec's request bindings and public response contract.

### Fixed

- Prepare stateful write responses before committing records. Document the
  empty 204 actually returned by stateful DELETE.
- Correct grouped query binding and document embedded body aliases in OpenAPI
  on FastAPI 0.115.0.
- Validate generated collection IDs against the item GET's resolved path constraints.

## [0.12.0] - 2026-12-11

### Added

- Add opt-in API security profiles for fixture identities, operation and resource authorization, response projections, and audited security decisions.
- Add fixture OAuth login, device authorization, and optional JWT/OIDC and HTTP Message Signatures.
- Simulate quotas, request and browser controls, mutual TLS, and signed webhook delivery.

### Fixed

- Require issuer and client opt-in for device authorization. Existing Databricks
  device fixtures must list the device grant on the relevant client registration.

## [0.11.0] - 2026-12-10

### Added

- Add local OAuth simulations with a shared token engine, configurable FastAPI
  routes, and opt-in bearer authentication for Semblance routes.
- Simulate client credentials and authorization code with S256 PKCE, refresh
  token rotation, revocation, and optional interactive consent.
- Configure grants, client authentication, discovery metadata, and response
  formats for custom OAuth providers.

### Changed

- Publish core through PyPI Trusted Publishing and create the GitHub Release
  in a separate job that can be retried on its own.
- Limit CI and release job permissions to the access each job needs.

### Fixed

- Bound generated list and pagination work with configurable
  `max_generation_attempts`. Oversized requests return HTTP 422 before generation.
- Clarify that custom OAuth consent pages must escape request fields when
  rendering HTML.

## [0.10.0] - 2026-10-27

### Breaking

- Require Python 3.11 or newer. Python 3.10 users must remain on Semblance 0.9.x.

### Changed

- Use Python 3.11 typing features, including `Self` for subclass-preserving
  constructors and fluent methods, and `TypedDict` for configuration sections.
- Read TOML configuration through the standard-library `tomllib` parser.
- Ship the `py.typed` marker so downstream type checkers can use Semblance's
  annotations.
- Prepare the independently versioned adapters for the same Python minimum and
  Semblance 0.10.x; see the [migration plan](docs/python_311_migration_plan.md).

### Fixed

- Config loads return independent defaults, so mutating one config cannot affect
  other simulators or later loads.
- Explicit `False` constructor options override enabled options in config files.
- Middleware runs with the first registered middleware outermost, as documented.
- Rate limits are isolated to each `SemblanceAPI` instance, preventing unrelated
  simulators with the same routes from consuming each other's quotas.
- Plain OpenAPI export works without optional HTTP test-client dependencies;
  the client backend is loaded only when sampling responses or exporting fixtures.
- Nested `ComputedFrom` fields can use values generated for their sibling fields.
- Invalid path-parameter validation errors return a JSON `422` response instead
  of failing while serializing the error details.
- Foundry search rejects malformed AND clauses instead of silently ignoring them.
- Databricks returns a client error for JSON bodies with invalid UTF-8 encoding.

## [0.9.2] - 2026-10-24 ([GitHub release](https://github.com/eddiethedean/semblance/releases/tag/v0.9.2))

### Fixed

- Fixture reloads apply transactionally, preserving adapter state when a new fixture fails to load.
- DBFS writes update in-memory state only after disk writes succeed.
- Fixture exports no longer report failed DELETE requests as successful 204 responses, and remove stale DELETE fixtures on re-export.

## [0.9.1] - 2026-10-24 ([GitHub release](https://github.com/eddiethedean/semblance/releases/tag/v0.9.1))

### Changed

- Reworked documentation navigation, quick starts, testing and stateful guides, CLI reference, and example inputs and outputs.
- Added a realistic-data walkthrough using optional Capper semantic types and a strict documentation build in CI.
- Updated core and adapter development extras and test setup instructions to use `httpx2` with Starlette's test client.
- Kept the runtime FastAPI minimum compatible with older supported applications, and limited newer FastAPI and Starlette requirements to development extras using `httpx2`.
- Aligned both adapter development extras with the `httpx2`-compatible FastAPI and Starlette minimums.

### Fixed

- The CLI resolves local app modules from the working directory when invoked through the installed `semblance` command, and module-only targets ignore imported API classes when choosing an app instance.
- Importing Semblance and running the CLI no longer require optional HTTP test-client dependencies; those are imported only when `test_client` is used.

## [0.9.0] - 2026-08-19

### Added

#### Phase 12 — Declarative simulation APIs
- Route `bearer_tokens` (401 when set; tokens never echoed).
- `ErrorCase` maps for status/body after input validates; complements `error_rate`.
- `FromJsonFixture` / `FromNestedFixture` JSON links (`strict` miss is opt-in).
- `PageTable` / `PageSlice` for token-keyed pages (not adapter page-token codecs).
- `ScenarioStep` per-route sequences (holds last step). Cookbook documents Pydantic `Field` validation.
- Adapter packages on this train: `semblance-foundry` 0.1.3 and `semblance-databricks` 0.1.2 (core range `semblance>=0.8.0,<1.0`).

### Fixed

- `page_table` is limited to `list[Model]` / `PageSlice[Model]` (not `PaginatedResponse`) and is honored on stateful list GET.
- Link validation walks `items` on `PageSlice` / `PaginatedResponse`. Bearer allow-lists accept `bytes` tokens and treat an empty list as open.

## [0.8.0] - 2026-08-19

### Added

#### Phase 10 — External API mock packages: Databricks
- Independently versioned `semblance-databricks` adapter under `packages/semblance-databricks/` (workspace compute, jobs, artifacts, permissions, SQL statements). Install separately: `pip install semblance-databricks`.
- Adapter packages on this train: `semblance-foundry` 0.1.2 and `semblance-databricks` 0.1.1 (core range `semblance>=0.7.0,<0.9`). Earlier adapter tags `foundry-v0.1.1` and `databricks-v0.1.0` remain valid.

### Changed

#### Phase 11 — Core infrastructure for multi-package development
- CI and release pytest run as independent slices (`core` / `foundry` / `databricks`) on the same OS/Python matrix; lint, mypy, and security stay workspace-wide.
- Pip cache keys hash root and both adapter `pyproject.toml` files.
- Import-boundary tests forbid cross-adapter imports and private `semblance._*` modules.
- Contributor docs: one clean-clone install for all three packages and the three pytest slice commands.
- Root `dev` extra pins `ruff==0.16.3` to match CI.

### Fixed

- Stateful lookups compare path ids as strings so integer `id` fields match GET/PUT/PATCH/DELETE.
- Nested `list[Model]` fields no longer crash response generation.
- `ComputedFrom` can depend on Polyfactory-generated sibling fields.
- OpenAPI documents path parameters and DELETE-without-body as 204.
- `DateRangeFrom` on date inputs includes the full end day.
- `semblance run --reload` uses a FastAPI import string; POST `/{id}` stores on the collection; list `filter_by` works in stateful mode.
- Adapter CLI: `--token` for strict auth; `validate` applies fixtures; Foundry search page tokens are filter-scoped.
- Databricks: reject negative DBFS offsets; SQL chunk indexes cannot wrap; job submit requires a real job id.

## [0.7.0] - 2026-08-18

### Added

#### Phase 9 — External API mock packages: Foundry
- Independently versioned `semblance-foundry` adapter under `packages/semblance-foundry/` (ontology-read MVP). Install separately: `pip install semblance-foundry`. The `semblance` library API is unchanged from 0.6.1.
- Workspace pytest, ruff, mypy, and CI include the Foundry package; contributor docs cover multi-package editable installs.
- Docs: Foundry adapter guide, Foundry package plan, and Databricks package plan.

## [0.6.1] - 2026-06-06

### Fixed

- **Pagination `total`** — `PaginatedResponse.total` now reflects the simulated dataset size (items generated before slicing) instead of `offset + len(items)`, which was incorrect when the pool was short.

### Changed

- Test suite reorganized into feature-based modules with stronger assertions for pagination, `filter_by`, stateful CRUD, validation, and CLI.

## [0.6.0] - 2025-02-23

### Added

#### Phase 8 — UX & Ergonomics
- **CLI onboarding** — `semblance init` scaffolds a minimal runnable app (optional `semblance.yaml`); `semblance validate module:attr` validates routes, links, and config without starting a server (CI/pre-commit friendly); `semblance run module` infers `:api`/`:app` when unambiguous, with improved `--help` and copy/paste examples.
- **Faster-to-fix errors** — Link bindings validated at `as_fastapi()` (e.g. invalid `FromInput("typo")`) with route/model/field in the error; duplicate endpoint errors include HTTP method and path; stateful 404s can include collection and id (behind `verbose_errors` flag).
- **Docs** — Troubleshooting/FAQ (common 404/422/429, stateful, link issues); Concepts overview (input/output models, links, seeding, stateful store, simulation options); Cookbook/recipes (pagination, stateful CRUD, request links, rate limiting, property tests).

## [0.5.0] - 2025-02-23

### Added

#### Phase 6 — Stateful CRUD & Export
- **Stateful GET by id** — For routes like `/users/{id}`, returns the stored item when `stateful=True`, or 404 if not found.
- **Stateful PUT** — Upsert by path + id: replaces existing or adds new; returns the upserted instance.
- **Stateful PATCH** — Update by id; returns 404 if the item is not in the store.
- **Stateful DELETE** — Removes item by id; returns 204 when found, 404 when not.
- **Export and CLI** — `export fixtures` and OpenAPI example generation include PUT, PATCH, DELETE (path params and minimal body).
- **OpenAPI** — 429 response documented when `rate_limit` is set; optional response descriptions for simulated error codes.

#### Phase 7 — Developer Experience & Extensibility
- **Request links** — `FromHeader(name)` and `FromCookie(name)` to bind output fields to request headers and cookies.
- **Config file** — Optional defaults from `semblance.yaml` or `[tool.semblance]` in pyproject.toml via `SemblanceAPI(config_path=...)` or `SemblanceAPI.from_config()` (seed, validate_responses, stateful).
- **Pytest plugin** — Markers `@pytest.mark.semblance(app="module:attr")` and `@pytest.mark.semblance_property_tests(app="...")`; fixtures `semblance_api`, `semblance_client`; parametrized property tests per endpoint.
- **Reproducible failures** — On Hypothesis failure in `test_endpoint`, error message includes "Reproduce with curl:" and "Or Python:" snippets.
- **Mount and middleware** — `api.mount_into(parent_app, path_prefix)`; `api.add_middleware(MiddlewareClass, **kwargs)` in `as_fastapi()`.

#### Documentation and examples
- **Guides** — Request Links guide (`guides/request-links.md`) for FromHeader and FromCookie.
- **Examples** — Phase 5: `put_patch_delete` (PUT/PATCH/DELETE); Phase 6: `stateful_crud` (full CRUD); Phase 7: `request_links` (headers and cookies). All wired in `run_examples.py` and docs nav.

### Fixed

- **TestClient** — `test_from_cookie_binding` now sets cookies on the client instance instead of per-request, resolving Starlette/httpx deprecation warning.

## [0.4.0] - 2025-02-23

### Changed

- **Typing** — Stricter type annotations: `api.py` stateful PUT/PATCH narrow `response` to `BaseModel`; `property_testing` uses `_HTTPClientProtocol`/`_ResponseProtocol`; `plugins` `LinkProtocol.resolve` and `register_link` typed; `export` uses `JSONResponse` alias. Mypy: `warn_unused_ignores`, `no_implicit_optional`, and `strict_optional` overrides per module; removed unused `type: ignore` in `cli.py`. Test fixtures: explicit `SemblanceAPI` return types where applicable.
- **Tests** — `test_post_with_seed_from_input` made deterministic by supplying date range in POST body so `DateRangeFrom` override is used.
- **Lint** — Unused imports removed and import order fixed in tests (ruff).

## [0.3.0] - 2025-02-23

### Added

#### Phase 5 — Testing & Validation
- **PUT, PATCH, DELETE** — `@api.put()`, `@api.patch()`, `@api.delete()`; DELETE with `output=None` returns 204 No Content, or 200 with generated body
- **Rate limiting** — `rate_limit=N` per endpoint (sliding 1s window); returns 429 when exceeded (`src/semblance/rate_limit.py`)
- **Response validation** — `SemblanceAPI(validate_responses=True)` validates generated responses against the output model (dev/CI)
- **Property-based testing** — `semblance.property_testing`: `strategy_for_input_model()`, `test_endpoint()` with Hypothesis (optional dep in `[dev]`)
- Phase 5 tests in `tests/test_phase5.py`

### Changed
- **Typing** — `disallow_untyped_defs = true` for `semblance.*`; annotations added in `cli.py`, `export.py`, `conftest.py`; mypy fixes for api/factory/property_testing
- **Docs** — README, roadmap, guides (simulation-options, testing, input-output-binding, api), and planning doc updated for Phase 5 and new options

## [0.2.2] - 2025-02-13

### Fixed

- `filter_by` now applied when using `PaginatedResponse[Model]` (was ignored previously)

### Added

- Phase 5 to roadmap: property-based testing, PUT/PATCH/DELETE, response validation, rate limiting

### Changed

- README: feature matrix replacing competitors table, Read the Docs links, emoji icons with hover tooltips

## [0.2.1] - 2025-02-13

### Added

- Example docs: full Semblance code in each example page with reproducible outputs
- run_examples.py: doc_basic, doc_pagination, doc_nested, doc_stateful, doc_advanced, doc_error_simulation, doc_plugins

### Fixed

- CLI `--reload` now resolves SemblanceAPI via `as_fastapi()` so `app:api` works with reload
- CLI guards against `spec.loader` being None (e.g. namespace packages)

## [0.2.0] - 2025-02-13

### Added

- GitHub Actions CI (test matrix, ruff, mypy, bandit, pip-audit)
- Release workflow with PyPI publish on version tags
- Pre-commit hooks (ruff, pre-commit-hooks)
- CONTRIBUTING.md, SECURITY.md, LICENSE.md
- Bandit and pip-audit in dev dependencies
- CLI guide and Plugins guide
- Error-simulation and plugins example galleries with runnable scripts

### Changed

- README: Ruff badge, GitHub links, CONTRIBUTING reference
- Development Status: Alpha to Beta
- Package metadata: authors, license, project URLs

## [0.1.0] - 2025-02-13

### Added

#### Phase 1 — MVP
- SemblanceAPI core with GET endpoints
- Query parameter inputs and single/list outputs
- FromInput binding and DateRangeFrom constraint
- Polyfactory integration for response generation
- FastAPI app export and basic test client

#### Phase 2 — Practical Expansion
- POST endpoints with body models
- Path parameter support (GET and POST)
- Pagination helpers (PageParams, PaginatedResponse)
- Deterministic seeding (`SemblanceAPI(seed=)`, `seed_from=`)
- Error response simulation (`error_rate`, `error_codes`)
- Response count constraints (`list_count=`, `list_count="field"`)

#### Phase 3 — Advanced Simulation
- Conditional dependencies (WhenInput)
- Cross-field constraints (ComputedFrom)
- Collection filtering constraints (`filter_by=`)
- Nested model linking
- Optional stateful mode (`SemblanceAPI(stateful=True)`)
- Latency and jitter simulation (`latency_ms=`, `jitter_ms=`)

#### Phase 4 — Ecosystem & Polish
- Plugin system for custom links
- OpenAPI schema annotations (summary, description, tags)
- CLI runner (`semblance run`, `semblance export`)
- Frontend mock export (OpenAPI schema + JSON fixtures)
- Documentation site (MkDocs)
- Example galleries

[Unreleased]: https://github.com/eddiethedean/semblance/compare/v0.13.0...HEAD
[0.13.0]: https://github.com/eddiethedean/semblance/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/eddiethedean/semblance/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/eddiethedean/semblance/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/eddiethedean/semblance/compare/v0.9.2...v0.10.0
[0.9.2]: https://github.com/eddiethedean/semblance/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/eddiethedean/semblance/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/eddiethedean/semblance/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/eddiethedean/semblance/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/eddiethedean/semblance/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/eddiethedean/semblance/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.6.0
[0.5.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.5.0
[0.4.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.4.0
[0.3.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.3.0
[0.2.2]: https://github.com/eddiethedean/semblance/releases/tag/v0.2.2
[0.2.1]: https://github.com/eddiethedean/semblance/releases/tag/v0.2.1
[0.2.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.2.0
[0.1.0]: https://github.com/eddiethedean/semblance/releases/tag/v0.1.0

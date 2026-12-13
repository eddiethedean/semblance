# Changelog

All notable changes to `semblance-databricks` are documented in this file.

## [Unreleased]

## [0.5.1] - 2026-12-13

### Fixed

- Preserve DBFS state on failed writes and enforce file and byte limits before committing.
- Validate cluster, library, pagination, and SQL fixture callback inputs.
- Avoid reusing job IDs still referenced by fixture runs and keep pagination revision checks consistent.

## [0.5.0] - 2026-12-11

### Added

- Add shared security profiles for fixture PATs and OAuth identities, workspace isolation, resource ACL checks, and protected run and SQL results.
- Add fixture browser login and opt-in device authorization with confirmation. Requires Semblance 0.12.0.

## [0.4.0] - 2026-12-10

### Added

- Add opt-in workspace OAuth client credentials for configured service principals,
  with Databricks discovery and token endpoints.
- Accept locally issued OAuth access tokens in strict auth mode.
- Verify `databricks-sdk==0.57.0` OAuth M2M against a loopback server in CI.
- Add Databricks workspace OAuth U2M authorization with S256 PKCE and refresh tokens.
- Support public app registrations, configurable single-use refresh rotation, and
  an optional absolute session lifetime.
- Verify the pinned SDK consent callback and rotated refresh flow over loopback HTTP.

### Changed

- Use core Semblance's OAuth engine and router. Requires `semblance>=0.11.0,<1.0`.
- Require `application/json` on REST routes that parse JSON and stream those
  request bodies under the configurable `max_json_body_bytes` limit.

### Fixed

- Reject DBFS content over the total byte cap before base64 decoding it.
- Return HTTP 400 for invalid numeric offsets in page tokens and non-finite
  values in integer fields.
- Omit static bearer token values from configuration representations.

## [0.2.0] - 2026-10-27

### Changed

- Require Python 3.11+ and Semblance `>=0.10.0,<1.0`. Python 3.10 users can
  continue using adapter 0.1.x with Semblance 0.9.x.
- Add a `[test]` extra for the public in-process test-client helpers.
- Annotate fixture-loading methods with `typing.Self` so subclasses retain their
  type through fluent calls.
- Return a Databricks-style 400 error for request bodies containing invalid
  Unicode encoding.

## [0.1.2] - 2026-08-19

### Changed

- Depend on `semblance>=0.8.0,<1.0` so the adapter installs with Semblance 0.9.x. No new Databricks operations.

## [0.1.1] - 2026-08-19

### Changed

- Depend on `semblance>=0.7.0,<0.9` so the adapter installs with Semblance 0.8.x. No new Databricks operations.

### Fixed

- Reject negative DBFS offsets; `put` overwrite respects the backend size cap.
- SQL statement `chunk_index` does not wrap; warehouse path uses `{warehouse_id}`.
- Job submit-run requires an existing job; deleting a job or warehouse drops its permissions.
- CLI `--token` is required when `--auth strict`; `--host` is not overridden by env; `validate` applies the fixture.

## [0.1.0] - 2026-08-19

Workspace compute / jobs / artifacts / permissions / SQL-statement MVP (Phase 10 A–D).

### Added

- Package `semblance-databricks` with `DatabricksMock` / `DatabricksMockConfig`
- Fixture v1 loader, bundled `acme` workspace, `load_bundled_fixture()`, deterministic IDs
- Auth modes `disabled`, `optional` (default), `strict`
- Databricks `{error_code, message}` errors and checksummed page tokens
- Virtual clock (`tick()`) for cluster and run lifecycle
- Operations listed in `compatibility.yaml` (docs date 2026-08-19)
- CLI: `serve` (port 8766; bundled acme if `--fixture` omitted), `validate`, `fixture init`, `operations`
- HTTP contract tests; optional `sdk` extra (`databricks-sdk==0.57.0`) skipped unless installed

### Fixed

- Job and run create IDs no longer overwrite bundled fixture `1001` / `2001`
- Jobs create persists top-level JobSettings (`tasks`, etc.)
- Cancel of terminal runs returns `INVALID_STATE`
- Page tokens reject HMAC length mismatch and stale revision after writes
- Invalid JSON bodies return 400 instead of empty-object creates
- DBFS put stores base64 contents and refuses path traversal in the temp-dir backend

[Unreleased]: https://github.com/eddiethedean/semblance/compare/databricks-v0.5.1...HEAD
[0.5.1]: https://github.com/eddiethedean/semblance/compare/databricks-v0.5.0...databricks-v0.5.1
[0.5.0]: https://github.com/eddiethedean/semblance/compare/databricks-v0.4.0...databricks-v0.5.0
[0.4.0]: https://github.com/eddiethedean/semblance/compare/databricks-v0.2.0...databricks-v0.4.0
[0.2.0]: https://github.com/eddiethedean/semblance/compare/databricks-v0.1.2...databricks-v0.2.0
[0.1.2]: https://github.com/eddiethedean/semblance/compare/databricks-v0.1.1...databricks-v0.1.2
[0.1.1]: https://github.com/eddiethedean/semblance/compare/databricks-v0.1.0...databricks-v0.1.1
[0.1.0]: https://github.com/eddiethedean/semblance/releases/tag/databricks-v0.1.0

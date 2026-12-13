# Changelog

All notable changes to `semblance-foundry` are documented in this file.

## [Unreleased]

## [0.4.1] - 2026-12-13

### Fixed

- Apply concurrent fixture object batches atomically and reject duplicate primary keys.
- Validate pagination limits and invalidate page tokens when fixtures are reloaded.

## [0.4.0] - 2026-12-11

### Added

- Add shared security profiles for Multipass fixture identities, ontology object and property rules, and query authorization. Requires Semblance 0.12.0.

## [0.3.0] - 2026-12-10

### Changed

- Use core Semblance's OAuth engine and router. Requires `semblance>=0.11.0,<1.0`.

### Added

- Simulate the Multipass OAuth client credentials grant with form or HTTP Basic
  client authentication and expiring access tokens accepted in strict auth mode.
- Simulate authorization code with S256 PKCE, refresh token rotation with reuse
  detection, and access and refresh token revocation.
- Add opt-in interactive OAuth consent with browser-bound, single-use Allow/Deny
  submissions while keeping automatic approval as the default.
- Add a runnable same-origin browser example using pinned `@osdk/oauth@1.16.0`.

### Fixed

- Return HTTP 400 for invalid numeric offsets in page tokens.
- Omit static bearer token values from configuration representations.

## [0.2.0] - 2026-10-27

### Changed

- Require Python 3.11+ and Semblance `>=0.10.0,<1.0`. Python 3.10 users can
  continue using adapter 0.1.x with Semblance 0.9.x.
- Add a `[test]` extra for the public in-process test-client helpers.
- Annotate fixture-loading methods with `typing.Self` so subclasses retain their
  type through fluent calls.
- Reject malformed non-object clauses in nested `and` search filters instead of
  silently ignoring them.

## [0.1.3] - 2026-08-19

### Changed

- Depend on `semblance>=0.8.0,<1.0` so the adapter installs with Semblance 0.9.x. No new Foundry operations.

## [0.1.2] - 2026-08-19

### Changed

- Depend on `semblance>=0.7.0,<0.9` so the adapter installs with Semblance 0.8.x. No new Foundry operations.

### Fixed

- Search page tokens include where/select so paging cannot cross filter scopes.
- `validate` applies the fixture (dangling links fail); `load_fixture` clears prior state and keeps query callbacks.
- CLI `--token` is required when `--auth strict`; `--host` is not overridden by env.

## [0.1.1] - 2026-08-19

### Fixed

- Page tokens reject HMAC length mismatch and stale revision after writes (400 `InvalidPageToken` instead of 500 or a silent offset).

## [0.1.0] - 2026-08-18

Ontology-read MVP. Independently versioned from `semblance` 0.7.0.

### Added

- Package `semblance-foundry` with `FoundryMock` / `FoundryMockConfig`
- Fixture v1 loader, bundled `acme` ontology, `load_bundled_fixture()`, deterministic RIDs
- Auth modes `disabled`, `optional` (default), `strict`
- Foundry-style error envelope and checksummed page tokens
- Ontology-read operations listed in `compatibility.yaml` (docs date 2026-08-18)
- CLI: `serve` (bundled acme if `--fixture` omitted), `validate`, `fixture init`, `operations`
- HTTP contract tests; optional `sdk` extra (`foundry-platform-sdk==1.101.0`) skipped unless installed

[Unreleased]: https://github.com/eddiethedean/semblance/compare/foundry-v0.4.1...HEAD
[0.4.1]: https://github.com/eddiethedean/semblance/compare/foundry-v0.4.0...foundry-v0.4.1
[0.4.0]: https://github.com/eddiethedean/semblance/compare/foundry-v0.3.0...foundry-v0.4.0
[0.3.0]: https://github.com/eddiethedean/semblance/compare/foundry-v0.2.0...foundry-v0.3.0
[0.2.0]: https://github.com/eddiethedean/semblance/compare/foundry-v0.1.3...foundry-v0.2.0
[0.1.3]: https://github.com/eddiethedean/semblance/compare/foundry-v0.1.2...foundry-v0.1.3
[0.1.2]: https://github.com/eddiethedean/semblance/compare/foundry-v0.1.1...foundry-v0.1.2
[0.1.1]: https://github.com/eddiethedean/semblance/compare/foundry-v0.1.0...foundry-v0.1.1
[0.1.0]: https://github.com/eddiethedean/semblance/releases/tag/foundry-v0.1.0

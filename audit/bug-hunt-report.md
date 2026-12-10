# Bug hunt — 2026-10-24

Reviewed commit: 1e51b17ecc138b146a8e5ef3f482b459ce6c7ffc.

## Executive summary

8 confirmed defects; 8 new GitHub issues created and labeled bug. 0 existing matches or updates. 0 critical, 2 high, 6 medium, 0 low. No low-confidence findings were filed.

Reviewed core route handling, generation/link resolution, state, export, configuration, validation, authentication/rate limiting, adapter pagination, fixtures, Foundry search, and Databricks operations. Reviewed all 10 pre-existing GitHub issues including recently closed issues; there were no open PRs. Documented limitations (including replacement PATCH behavior, path-input defaults, and repeated seeded IDs) were excluded. This is a broad code and reproduction audit, not proof that no further defects exist; concurrency was inspected but not stress-tested.

## Issues created, in recommended fix order

| Priority | Issue | Severity | Fix |
|---|---|---|---|
| 1 | [#11: Failed fixture loads erase existing state in both adapters](https://github.com/eddiethedean/semblance/issues/11) | High | Load and validate into temporary state, then commit only after successful application; preserve callback and mutation-facade references. |
| 2 | [#12: Failed DBFS disk writes still commit in-memory file contents](https://github.com/eddiethedean/semblance/issues/12) | High | Stage disk writes atomically and commit the in-memory node/revision only after successful persistence, or roll back all state on errors. |
| 3 | [#13: Fixture export reports successful DELETE when the endpoint returns 401](https://github.com/eddiethedean/semblance/issues/13) | Medium | Return status and payload separately from _sample_request; emit a 204 fixture only for an observed 204. Apply the same distinction to OpenAPI examples. |
| 4 | [#14: Nested ComputedFrom crashes when its dependency is a generated field](https://github.com/eddiethedean/semblance/issues/14) | Medium | Build nested models through _build_with_computed so base fields exist before computed dependencies are evaluated. |
| 5 | [#15: Path validator errors become HTTP 500 during error serialization](https://github.com/eddiethedean/semblance/issues/15) | Medium | Normalize error details to JSON-safe values or omit/serialize exception context; use the same handling for DELETE's manual validation. |
| 6 | [#16: Independent SemblanceAPI instances share rate-limit quotas](https://github.com/eddiethedean/semblance/issues/16) | Medium | Own a RateLimiter per SemblanceAPI or include a stable instance namespace in its keys. |
| 7 | [#17: Foundry search silently ignores malformed AND clauses](https://github.com/eddiethedean/semblance/issues/17) | Medium | Validate every clause recursively before evaluating any object; reject non-object clauses rather than dropping them. |
| 8 | [#18: Invalid JSON byte encoding raises an unhandled server error](https://github.com/eddiethedean/semblance/issues/18) | Medium | Catch UnicodeDecodeError alongside JSONDecodeError and return the existing invalid JSON response. |

The requested top-10 fix list contains eight entries because eight defects were confirmed.

## Most dangerous confirmed bug

#11: a failed fixture reload destroys the previously loaded simulator state in both adapters. A missing replacement file alone is enough to empty the dataset. Fix transactional fixture replacement first. #12 is the next data-integrity priority because a failed DBFS write becomes observable as committed without a revision change.

## Verification

- Existing suite: 347 passed, 2 skipped.
- Explicit adapter-only run: 140 passed, 2 skipped (a subset of the full suite, not additional tests).
- All eight standalone reproduction functions executed successfully and asserted current defective behavior.
- Initial CLI failures were traced to a stale local installation. Installing all three current packages editable into .venv resolved them; no issue was filed for that environment problem.
- No production source files were modified. Audit artifacts live in audit/.

Re-run the defect demonstrations with: `.venv/bin/python audit/reproduce_bug_hunt.py`.

## Existing issues updated

None; no reasonable duplicate was found. Closed feature requests #1 and #3–#10 do not report these defects; open #2 concerns binary endpoint support.

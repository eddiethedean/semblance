# Run a simulator locally or in CI

Use the [in-process client](testing.md) for fast Python tests. Start a loopback
HTTP server when the client uses a real socket, runs in another process, or
needs a browser OAuth redirect. The adapter SDK guides show both the client
URL and the local credentials it sends.

## Start, wait, and stop

1. Start one simulator per isolated test suite, or one per parallel job.
   Bind to `127.0.0.1` and pick an unused port.
2. Wait for an HTTP success from a known fixture route or `/openapi.json`.
   Report startup logs and fail after a deadline if it never responds.
3. Point the client at that loopback URL. Use fixture-only tokens, signing
   keys, and data. In browser tests, register the exact callback origin and path.
4. Stop the server in job teardown, including on assertions and timeouts.

Store state, quotas, scenario progress, and OAuth state are process-local.
Use one worker for a stateful scenario. Restarting or reloading can discard
state. Use an isolated fixture per job. See the
[security profiles guide](security.md) for local policy tests and the
[security policy](https://github.com/eddiethedean/semblance/security/policy)
for support and disclosures.

## Size generated lists

For an offset example with `offset=30` and `limit=20`, core plans for
50 generation attempts. Adding `filter_by` can raise that planned budget
to 250. The default maximum is 1,000 attempts per generated list response.
Use a finite `PageTable` or stored data for an expected fixed dataset.
Measure representative requests with the intended field types, list
sizes, and policies. See [generation budget](pagination.md#generation-budget).

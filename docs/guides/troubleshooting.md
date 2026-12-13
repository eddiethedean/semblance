# Troubleshooting

Common issues and how to fix them.

## Every seeded request returns the same error

**Cause:** The route explicitly enables `error_rate`, and a global seed or `seed_from` makes error selection repeat. The same seed produces the same success or failure status on each call. Seeding alone does not enable errors.

**Fix:** Use `error_rate=0` for a successful route, omit seeds when you want probabilistic failures across repeated calls, or use [scenario steps](simulation-options.md#scenario-steps) for a specified sequence such as 503 followed by 200.

## Generated strings do not look like names or emails

**Cause:** A plain `str` describes a string without describing its meaning.

**Fix:** Use [Capper semantic types](realistic-data.md), link the value from an input or fixture, or compute it from other output fields.

## 404 on stateful GET / PATCH / DELETE by id

**Symptom:** Request to e.g. `GET /users/abc` returns 404 when you expected a stored item.

**Causes:**

- The id is not in the store (no POST or PUT created it, or the store was cleared).
- The path param name must match what Semblance uses for the store: the first path parameter (e.g. `{id}`) is the id field. The collection path is derived by stripping the last `/{param}` segment (e.g. `/users/{id}` → `/users`).

**Fix:** Create the resource first (POST or PUT), or use its correct ID. On operations with concealment disabled, use `SemblanceAPI(verbose_errors=True)` to include `collection`, `id_field`, and `id_value` in stateful 404 responses.

See [Stateful Mode](stateful-mode.md).

## Stateful writes return 409 or 422

A typed collection POST can return 409 when its generated ID is already
stored. Fixed seeds can repeat generated IDs. Bind unique IDs from the
request or use PUT with a distinct path ID.

A 422 with an identity error means the generated or serialized ID cannot
be used with the item route. Check the item GET's path converter, type and
constraints, and verify that a custom serializer keeps the ID value.
See [stateful identities](stateful-mode.md#ids-and-collection-paths).

## 422 validation errors

A 422 from request validation has an array of issues in `detail`. Check the
query, body, or path parameters against the input model in `/openapi.json`.
See [Input and output binding](input-output-binding.md).

A generation budget error has a message in `detail` that names the limit.
Reduce the requested list size or offset, or adjust the
[generation budget](pagination.md#generation-budget).

`ErrorCase` and `ScenarioStep` can also intentionally return 422 with a custom
`detail` value. Check the route's [simulation options](simulation-options.md)
if neither message matches.

## 429 in tests

**Symptom:** Requests return 429 (rate limit exceeded) during tests.

**Cause:** The endpoint has `rate_limit=N` and the test sends more than N requests per second (sliding window).

**Fix:** Disable rate limiting for that endpoint (`rate_limit=None`), use a higher value, or space out requests. Use a fixed `seed` for deterministic responses when you don’t care about rate-limit behavior in the test.

See [Simulation Options](simulation-options.md).

## 401 Unauthorized on a Semblance route

**Symptom:** Core `SemblanceAPI` route returns 401.

**Cause:** A static bearer allow-list, OAuth guard, security profile, or
custom FastAPI dependency can reject missing or invalid credentials.

**Fix:** Check the operation's security requirements and send the configured
test credential. For a scoped OAuth route, use a live fixture token with
the requested scopes. Missing scopes can produce a 403. See the
[route security guide](route-signatures.md#guards-oauth-and-operation-policies).

See [Simulation Options](simulation-options.md).

## Response doesn’t match query (e.g. wrong name)

**Symptom:** You pass `?name=alice` but the response has a different or generated name.

**Cause:** The output field is bound with `FromInput("name")` but the name doesn’t match a field on the **input model** for that endpoint (e.g. a typo like `FromInput("nam")`), or the input model doesn’t have that field.

**Fix:** Ensure the link’s field name exactly matches a field on the input model. Enable `SemblanceAPI(validate_links=True)` to get startup errors for invalid link bindings, or run `semblance validate app:api`.

See [Input and Output Binding](input-output-binding.md).

## Duplicate endpoint error

**Symptom:** `ValueError: Duplicate METHOD endpoint registered for path '...'` when building the app.

**Cause:** The same (path, method) is registered more than once (e.g. two `@api.get("/users")` handlers).

**Fix:** Register only one handler per (path, method). Remove or merge the duplicate decorator.

## Module / attr not found

**Symptom:** `semblance run app:api` or `semblance validate app:api` fails with “Module … not found” or “Attribute … not found”.

**Causes:**

- The working directory or `PYTHONPATH` doesn’t allow importing the module (e.g. run from the project root, or set `PYTHONPATH`).
- The module:attr is wrong (e.g. the variable is named `api` but you passed `app`).

**Fix:** Run from the directory that contains the package/module, or add it to `PYTHONPATH`. Use `module:attr` (e.g. `app:api` or `app:app`). If you pass only the module and there’s a single SemblanceAPI or FastAPI in it, the CLI infers the attr.

See [CLI](cli.md).


## Install and startup FAQ

| Symptom | Check |
|---|---|
| `semblance` command missing | Run `python -m pip show semblance` in the intended environment. Activate it or invoke the executable in its scripts directory. |
| A different version installs than expected | Check `python --version` and `python -m pip show semblance`. Python 3.10 resolves to older packages. See [Install](installation.md). |
| Address already in use | Stop the previous server or pass a different `--port`. Update the URL and any registered browser callback accordingly. |
| YAML settings appear ignored | Check that the builder loads the file, PyYAML is installed, and the path resolves from the launch directory. See [configuration](cli.md#configuration). |
| Missing `httpx2` during pytest or export | Install the [HTTP client dependencies](installation.md#install-by-task). Schema-only export works with the base package. |
| Two resources have the same generated ID | A fixed global seed can repeat IDs. Bind IDs from the request as in the [two-record CRUD example](../examples/stateful_crud.md). |
| A later page reports a larger `total` | Generated offset pages build a fresh pool for each request. See [pagination](pagination.md) for finite declared pages. |
| OAuth request fails after changing host or port | Compare the requested callback URL with the registered URL and inspect the requested grant and scopes. See [OAuth simulation](oauth.md). |
| Profile request returns 403 or an unexpected 404 | Check the matched operation policy, scopes, and resource grants. For a concealed 404, correlate the request ID with the in-process audit snapshot. See [API security profiles](security.md). |
| Unexpected 429 with a security profile | Check profile quotas as well as the route's rate limit. Use a fresh runtime to rerun the sequence. |

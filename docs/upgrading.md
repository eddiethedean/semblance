# Upgrade Semblance

Use the [support matrix](support.md) and the changelog for each package you
install. Upgrade in a fresh virtual environment first and run your client
tests against a representative fixture.

## Move from Python 3.10

The minimum became Python 3.11 in core 0.10 and both adapters' 0.2 releases.
Create a fresh environment with a [supported interpreter](guides/installation.md)
and reinstall your dependency set. If you must stay on Python 3.10, use
`semblance<0.10` and the relevant adapter's `<0.2` release line.
Compare this legacy combination with the published security support policy.

## Upgrade to Semblance 0.13

```bash
python -m pip install "semblance==0.13.0"
python -m pip check
semblance --help
```

If you use an adapter, install `semblance-foundry==0.4.1` or
`semblance-databricks==0.5.1` in the same environment. Both accept core
0.12.0 and later 0.x releases.

Existing explicit `input=` and `output=` declarations remain supported.
See [Route signatures](guides/route-signatures.md#migrate-an-explicit-declaration)
to adopt typed parameters and return annotations incrementally. Stateful item
DELETE still sends an empty 204 response, and OpenAPI now documents that
status even on a legacy route with an explicit output model. Regenerate
clients that use a previously exported schema. For stateful writes that adopt
signature inference, `status_code=`, or `response_model=`, verify the
[identity field and path constraints](guides/stateful-mode.md#ids-and-collection-paths).
Even a change to `status_code=` alone can make an explicit collection POST
return 409 for an ID already in the store.

## Upgrade from a release before 0.12

For Databricks fixtures that exercise device login, enable the issuer's
device configuration and add `DEVICE_GRANT` to the relevant client's
`grant_types`. If the device flow also needs refresh, include
`"refresh_token"`. Verify with your local device sign-in flow. See
[adapter security setup](guides/security.md#configure-the-adapter-profiles).

After upgrading, run the quick start, compare response shape rather than
generated names, and exercise authentication and pagination tests. If you
snapshot exact values, record the versions of Polyfactory, Faker, and
semantic-type dependencies with your snapshots.

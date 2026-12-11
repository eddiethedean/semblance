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

## Upgrade to the 0.12 release series

```bash
python -m pip install "semblance==0.12.0"
python -m pip check
semblance --help
```

Use adapter 0.4.0 for Foundry or 0.5.0 for Databricks alongside that core
version. These adapters require core 0.12.0 or newer within the 0.x range.

For Databricks fixtures that exercise device login, enable the issuer's
device configuration and add `DEVICE_GRANT` to the relevant client's
`grant_types`. If the device flow also needs refresh, include
`"refresh_token"`. Verify with your local device sign-in flow. See
[adapter security setup](guides/security.md#configure-the-adapter-profiles).

After upgrading, run the quick start, compare response shape rather than
generated names, and exercise authentication and pagination tests. If you
snapshot exact values, record the versions of Polyfactory, Faker, and
semantic-type dependencies with your snapshots.

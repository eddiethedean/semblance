# Supported versions

| Package | Release | Minimum Python | Requires core | Release notes |
|---|---:|---:|---|---|
| Semblance | 0.12.0 | 3.11 | — | [Core changelog](https://github.com/eddiethedean/semblance/blob/main/CHANGELOG.md) |
| Foundry adapter | 0.4.0 | 3.11 | `>=0.12.0,<1.0` | [Foundry changelog](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-foundry/CHANGELOG.md) |
| Databricks adapter | 0.5.0 | 3.11 | `>=0.12.0,<1.0` | [Databricks changelog](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-databricks/CHANGELOG.md) |

The CI package tests cover Python 3.11 and 3.12 on Linux and Python 3.12 on
Windows. The package metadata allows newer interpreters. See the
[CI matrix](https://github.com/eddiethedean/semblance/blob/main/.github/workflows/ci.yml)
for the verified combinations.

The adapters exercise pinned SDK versions in CI. Use the
[Foundry guide](guides/foundry.md#testing-with-the-official-sdk) and
[Databricks guide](guides/databricks.md#testing-with-the-official-sdk) to identify
the tested versions and workflows. The [security policy](https://github.com/eddiethedean/semblance/security/policy)
lists the release lines that receive security patches and the private reporting channel.

This site follows `main`. For the released documentation source, use the
[core 0.12.0 tag](https://github.com/eddiethedean/semblance/tree/v0.12.0/docs),
[Foundry 0.4.0 tag](https://github.com/eddiethedean/semblance/tree/foundry-v0.4.0/packages/semblance-foundry),
or [Databricks 0.5.0 tag](https://github.com/eddiethedean/semblance/tree/databricks-v0.5.0/packages/semblance-databricks).
See the [upgrade guide](upgrading.md) if you are moving from an earlier release.

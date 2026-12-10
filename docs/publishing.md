# Publishing to PyPI

This repository publishes independently versioned packages:

| Package | Prepared source version | Planned tag | PyPI |
|---|---|---|---|
| `semblance` | 0.12.0 | `v0.12.0` | https://pypi.org/project/semblance/ |
| `semblance-foundry` | 0.4.0 | `foundry-v0.4.0` | https://pypi.org/project/semblance-foundry/ |
| `semblance-databricks` | 0.5.0 | `databricks-v0.5.0` | https://pypi.org/project/semblance-databricks/ |

Publish core Semblance 0.12.0 first. Confirm its wheel is available from PyPI
before tagging either adapter. Both require `semblance>=0.12.0,<1.0`.
Python support details are in the [Python 3.11 migration plan](python_311_migration_plan.md).

Pushing a matching tag starts the [release workflow](https://github.com/eddiethedean/semblance/blob/main/.github/workflows/release.yml). It runs linting, type checks, installed package checks, tests, and security scans before building and uploading the package that matches the tag. The tag version must match the version in that package's `pyproject.toml`.

Do **not** tag `v0.1.0` for Foundry or Databricks — that pattern is reserved for core Semblance and would fail the version check.

## Prerequisites

1. **PyPI account** – [Register](https://pypi.org/account/register/) if needed.
2. **`semblance`, `semblance-foundry`, and `semblance-databricks`** – [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC). Publish jobs use `id-token: write` and must **not** set `username`/`password`.

Register the core publisher with these values:

| Field | Value |
|---|---|
| Owner | `eddiethedean` |
| Repository | `semblance` |
| Workflow filename | `release.yml` |
| Environment | `pypi-core` |

Each adapter publisher must use the same owner, repository, and workflow filename, with the Environment field left empty. Do not add a GitHub Environment to the adapter publish jobs. The core publish job uses the `pypi-core` GitHub Environment so its identity matches the core Trusted Publisher.

Configure the publisher for each project in that project's PyPI settings before pushing its next release tag. After a core release succeeds through Trusted Publishing, revoke the old core API token in PyPI and remove the `PYPI_API_TOKEN` GitHub secret; the workflow no longer uses it.

## Phase 0.12 release gates

The `build-core`, `build-and-publish-foundry`, and `build-and-publish-databricks`
jobs each require both reusable workflows below to pass for their tag. The core
`publish-core` job runs after `build-core` succeeds. See the
[Phase 0.12 release workflow](https://github.com/eddiethedean/semblance/blob/07f036f3c0bcc54c86c959ba5298554bdcc526d3/.github/workflows/release.yml).

- **Security profile installations.** Each matrix job installs the core, Foundry,
  and Databricks wheels and runs their security tests. The four configurations
  install core with no security extras (`base`), with `[oidc]`, with
  `[signatures]`, or with both (`[oidc,signatures]`). See the
  [security profiles workflow](https://github.com/eddiethedean/semblance/blob/07f036f3c0bcc54c86c959ba5298554bdcc526d3/.github/workflows/security-profiles.yml).
- **Pinned SDK compatibility** runs two jobs.

    - **Foundry.** The job tests the Python SDK (`foundry-platform-sdk` 1.101.0)
      and the TypeScript SDK in Chromium. It installs the browser dependencies
      from the npm lockfiles and builds and type-checks the browser OAuth example.
      See the [Foundry SDK job](https://github.com/eddiethedean/semblance/blob/07f036f3c0bcc54c86c959ba5298554bdcc526d3/.github/workflows/sdk-compatibility.yml#L46-L100).
    - **Databricks.** The job tests the Python SDK (`databricks-sdk` 0.57.0)
      and device sign-in using Databricks CLI 1.29.0. It verifies the CLI download
      against a pinned SHA-256 checksum. See the
      [Databricks SDK job](https://github.com/eddiethedean/semblance/blob/07f036f3c0bcc54c86c959ba5298554bdcc526d3/.github/workflows/sdk-compatibility.yml#L10-L44).

## Release checklist

1. Working tree clean; CI green on `main`.
2. Version in the target `pyproject.toml` matches the intended tag.
3. Changelog section dated (not `Unreleased`) with compare/tag links.
4. Foundry README / docs still say unofficial / not affiliated with Palantir.
5. Databricks README / docs still say unofficial / not affiliated with Databricks.
6. Tag the release commit on `main` after its CI run passes.

```bash
# Core Semblance
git tag v0.12.0
git push origin v0.12.0

# Foundry adapter, after Semblance 0.12.0 is available on PyPI
git tag foundry-v0.4.0
git push origin foundry-v0.4.0

# Databricks adapter, after Semblance 0.12.0 is available on PyPI
git tag databricks-v0.5.0
git push origin databricks-v0.5.0
```

You cannot reuse a version number once it has been published.

### Retry core GitHub Release creation

The core workflow builds the distributions in `build-core` and uploads them to
PyPI in `publish-core`. After PyPI accepts the upload, `create-core-release`
creates the GitHub Release using the same distributions.

If publication succeeds and GitHub Release creation fails, rerun just
`create-core-release` from the original Actions run. It downloads the existing
build artifact, and GitHub retains the successful `publish-core` result. See
[Re-run a specific job](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs#re-running-a-specific-job-in-a-workflow).

## Manual build (optional)

From the project root, for Test PyPI or a local check:

```bash
pip install build twine
artifacts=$(mktemp -d)
python -m build --outdir "$artifacts/core" .
python -m build --outdir "$artifacts/foundry" packages/semblance-foundry
python -m build --outdir "$artifacts/databricks" packages/semblance-databricks
python scripts/check_package_artifacts.py "$artifacts"
twine check --strict "$artifacts"/{core,foundry,databricks}/*
```

Use one publishing method for each version. For a manual release, upload just
the files for the target package. This example uploads core:

```bash
TWINE_USERNAME=__token__ TWINE_PASSWORD=pypi-YOUR_TOKEN twine upload "$artifacts/core/"*
```

To upload core to Test PyPI, run `twine upload --repository testpypi "$artifacts/core/"*`.

## After publishing

- **Semblance:** `pip install semblance` — https://pypi.org/project/semblance/
- **Foundry:** `pip install semblance-foundry` — https://pypi.org/project/semblance-foundry/
- **Databricks:** `pip install semblance-databricks` — https://pypi.org/project/semblance-databricks/
- GitHub Releases are created from the same tag (core wheels on `v*`, Foundry wheels on `foundry-v*`, Databricks wheels on `databricks-v*`).

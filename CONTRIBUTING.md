# Contributing to Semblance

Thanks for your interest in contributing to Semblance. This document covers how to set up a development environment and submit contributions.

## Development Setup

Use Python 3.11 or 3.12. From a clean clone:

```bash
git clone https://github.com/eddiethedean/semblance.git
cd semblance
python -m venv .venv
source .venv/bin/activate   # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pip install -e "packages/semblance-foundry[dev]"
pip install -e "packages/semblance-databricks[dev]"
pre-commit install   # optional
```

The adapters live at `packages/semblance-foundry/` and `packages/semblance-databricks/`. Root pytest, ruff, and mypy already include those trees.

## Running Checks

Before submitting a pull request, ensure the following pass:

- **Tests** (run from the project root so `examples.*` imports work). Prefer the same slices CI uses:

  ```bash
  pytest tests/ -v --cov=src/semblance -m "not sdk"
  pytest packages/semblance-foundry/tests -v --cov=packages/semblance-foundry/src/semblance_foundry -m "not sdk"
  pytest packages/semblance-databricks/tests -v --cov=packages/semblance-databricks/src/semblance_databricks -m "not sdk"
  ```

  Coverage gate for core (optional locally): `--cov-fail-under=73` on the `tests/` slice.

  If you add a new entry to `docs/guides/examples/run_examples.py` (the `EXAMPLES` list), the callable must return successfully; `test_run_examples_produces_valid_output` enforces that.

- **Lint (ruff)**
  ```bash
  ruff check src tests packages/semblance-foundry packages/semblance-databricks
  ruff format --check src tests packages/semblance-foundry packages/semblance-databricks
  ```

- **Type check (mypy)**
  ```bash
  mypy src packages/semblance-foundry/src packages/semblance-databricks/src
  ```

- **Security (bandit, pip-audit)**
  ```bash
  bandit -r src/ packages/semblance-foundry/src packages/semblance-databricks/src -ll
  pip-audit
  ```

See the [architecture overview](docs/architecture.md) for where to make
changes. For optional compatibility tests, use the
[Foundry](docs/guides/foundry.md#testing-with-the-official-sdk) and
[Databricks](docs/guides/databricks.md#testing-with-the-official-sdk) setup
instructions. Review pytest's skip summary before making a compatibility
claim. The Databricks device CLI compatibility job pulls the Ubuntu 24.04 `linux/amd64`
image pinned in `packages/semblance-databricks/tests/compat/device-cli-image.txt`.
Update that digest to refresh the image used by CI and the local compatibility
test. Update the shared pytest pin for all four installed security profiles in
`.github/workflows/security-profiles.yml`.

## Building documentation

Documentation is built with MkDocs and hosted on [Read the Docs](https://semblance.readthedocs.io/). To build locally:

```bash
pip install -e ".[docs]"
mkdocs serve
```

Open http://127.0.0.1:8000 to preview. Read the Docs builds from `.readthedocs.yaml` on each push.

Check the site before submitting documentation changes:

```bash
mkdocs build --strict
pytest tests/test_doc_examples.py -q
```

For changes to the first app, edit `examples/quickstart/app.py` and sync the
GitHub README snippet. The MkDocs pages include the Python file. Edit the
first tests in `docs/guides/testing.md`. Run
`python scripts/check_docs_quickstart.py site` after building with the
test dependencies and mypy installed. The script copies the rendered blocks
into a temporary consumer folder and runs mypy, validation, export, and pytest
there.

The docs CI job also runs `python scripts/check_docs_walkthroughs.py site`
against installed packages. Install the `[test,sdk]` extras for both adapters,
plus Hypothesis, `jsonschema`, and `capper[pydantic]`, to run it locally. It
exercises the rendered walkthroughs and cookbook recipes and checks fixture
field names and defaults against the Pydantic models. When modifying a
fixture model, update the corresponding
field table in `docs/api/`. Update reference directives when adding a public
export so the strict build can resolve it and the CI check can find it.

Edit each adapter's `compatibility.yaml` together with its contract tests
when behavior or fidelity changes. MkDocs builds the public coverage tables
from those manifests. Keep user-facing details in the guides and record
historical decisions in project plans.

The strict build checks navigation, page targets, and section links. CI runs it on every push and pull request. Keep sample responses aligned with the actual requests and installed dependency versions; use separate JSON blocks for separate responses.

## Submitting Changes

1. Create a branch from `main` for your changes
2. Make your changes with clear, focused commits
3. Ensure all checks pass locally
4. Open a pull request against `main`
5. Include a description of the change and any related issues

## Reporting Security Vulnerabilities

Please do not open public issues for security vulnerabilities. See [SECURITY.md](SECURITY.md) for how to report them responsibly.

## Code Style

We use [Ruff](https://docs.astral.sh/ruff/) for linting and formatting. Run `ruff check src tests packages/semblance-foundry packages/semblance-databricks` to verify style compliance.

Use Python 3.11 typing in maintained code: built-in collection generics and `|`
unions, `collections.abc` interfaces, `typing.Self` for subclass-preserving
methods, and `TypedDict` with `NotRequired` / `Required` for fixed dictionary
shapes. Keep dynamic `Any` at genuinely dynamic boundaries. Do not use Python
3.12-only type parameter syntax while 3.11 is the minimum.

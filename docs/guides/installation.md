# Install Semblance

Use Python 3.11 or newer. See [supported versions](../support.md) for the
tested interpreter matrix, current releases, and Python 3.10 migration options.

## Create an environment

In a new directory on Linux or macOS, run:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install semblance
```

In PowerShell on Windows, run:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install semblance
```

Use an installed interpreter such as `py -3.12` if Python 3.11 is unavailable.
If activation is restricted, use `.venv\Scripts\python.exe` for Python commands
and `.venv\Scripts\semblance.exe` for CLI commands.

Check the interpreter, installed version, and CLI before continuing:

```bash
python --version
python -m pip show semblance
semblance --help
```

## Install by task

| Task | What to install |
|---|---|
| Serve a simulator or export its OpenAPI schema | `python -m pip install semblance` |
| Run pytest against the simulator | `python -m pip install pytest "httpx2>=2.13" "fastapi>=0.133.0" "starlette>=1.3.1"` |
| Export response examples or fixtures | The same HTTP client dependencies as for pytest. Pytest itself is optional. |
| Load YAML configuration | `python -m pip install pyyaml` |
| Use signed JWTs or OIDC | `python -m pip install "semblance[oidc]"` |
| Use HTTP Message Signatures | `python -m pip install "semblance[signatures]"` |
| Serve a vendor simulator | `python -m pip install semblance-foundry` or `python -m pip install semblance-databricks` |
| Use an adapter in-process | Add `[test]` to the adapter package name. |

Continue with [Getting started](getting-started.md) or choose a
[vendor adapter](../index.md#adapter-packages). If a command fails, see
[troubleshooting](troubleshooting.md).

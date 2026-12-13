"""Check dependency direction in the core and the vendor adapters."""

from __future__ import annotations

import ast
from pathlib import Path

import semblance.api as api
import semblance.security as security
from semblance.factory import build_response
from semblance.pagination import PageSlice, PaginatedResponse

ROOT = Path(__file__).resolve().parents[1]
CORE_SRC = ROOT / "src" / "semblance"
FOUNDRY_SRC = ROOT / "packages" / "semblance-foundry" / "src"
DATABRICKS_SRC = ROOT / "packages" / "semblance-databricks" / "src"


def _skip_part(part: str) -> bool:
    return part.startswith("semblance_foundry-") or part.startswith(
        "semblance_databricks-"
    )


def _py_files(src: Path) -> list[Path]:
    return [p for p in src.rglob("*.py") if not any(_skip_part(x) for x in p.parts)]


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _is_pkg(mod: str, pkg: str) -> bool:
    return mod == pkg or mod.startswith(pkg + ".")


def _private_semblance(mod: str) -> bool:
    parts = mod.split(".")
    if parts[0] != "semblance":
        return False
    return any(part.startswith("_") for part in parts[1:])


def _violations(src: Path, *, forbidden_adapter: str) -> list[str]:
    found: list[str] = []
    for path in _py_files(src):
        rel = path.relative_to(ROOT)
        for mod in _imported_modules(path):
            if _is_pkg(mod, forbidden_adapter):
                found.append(f"{rel}: imports {mod}")
            if _private_semblance(mod):
                found.append(f"{rel}: imports private {mod}")
    return found


def test_foundry_does_not_import_databricks_or_private_semblance() -> None:
    assert _violations(FOUNDRY_SRC, forbidden_adapter="semblance_databricks") == []


def test_databricks_does_not_import_foundry_or_private_semblance() -> None:
    assert _violations(DATABRICKS_SRC, forbidden_adapter="semblance_foundry") == []


def test_security_keeps_route_iteration_private() -> None:
    assert not hasattr(security, "api_routes")


def test_api_preserves_consumer_imports() -> None:
    assert api.PageSlice is PageSlice
    assert api.PaginatedResponse is PaginatedResponse
    assert api.build_response is build_response
    for name in ("Simulation", "compile_endpoint", "build_app", "EndpointOptions"):
        assert not hasattr(api, name)


def test_route_internals_do_not_import_the_api_builder():
    modules = (
        "_app",
        "_collections",
        "_endpoint",
        "_execution",
        "_openapi",
        "_path_input",
        "_registration",
        "_route_signature",
        "_routing",
        "_writes",
    )
    assert not (CORE_SRC / "_responses.py").exists()
    violations = []
    for module in modules:
        path = CORE_SRC / f"{module}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            forbidden = False
            if isinstance(node, ast.Import):
                forbidden = any(
                    _is_pkg(name.name, "semblance.api") for name in node.names
                )
            elif isinstance(node, ast.ImportFrom):
                source = node.module or ""
                if node.level == 1:
                    source = f"semblance.{source}" if source else "semblance"
                forbidden = _is_pkg(source, "semblance.api") or (
                    source == "semblance"
                    and any(
                        name.name in {"SemblanceAPI", "api", "*"} for name in node.names
                    )
                )
            if forbidden:
                violations.append(f"{path.name}:{node.lineno} imports semblance.api")
    assert violations == []

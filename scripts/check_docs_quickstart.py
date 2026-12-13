"""Run the published Home → Testing journey in a temporary consumer directory."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory


class CodeBlocks(HTMLParser):
    """Collect code from the same HTML that readers copy."""

    def __init__(self, page: Path) -> None:
        super().__init__()
        self.blocks: list[str] = []
        self._block: list[str] | None = None
        self.feed(page.read_text(encoding="utf-8"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "pre":
            self._block = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "pre" and self._block is not None:
            self.blocks.append("".join(self._block))
            self._block = None

    def handle_data(self, data: str) -> None:
        if self._block is not None:
            self._block.append(data)


def main(site: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    starter = next(
        block
        for block in CodeBlocks(site / "index.html").blocks
        if "class UserQuery" in block
    )
    guide_starter = next(
        block
        for block in CodeBlocks(site / "guides/getting-started/index.html").blocks
        if "class UserQuery" in block
    )
    assert starter.strip() == guide_starter.strip()
    assert starter.strip() in (root / "README.md").read_text(encoding="utf-8")
    reference_route = next(
        block
        for block in CodeBlocks(site / "api/index.html").blocks
        if "def users(query: Annotated[UserQuery, Query()])" in block
    )
    test_source = next(
        block
        for block in CodeBlocks(site / "guides/testing/index.html").blocks
        if "def test_invalid_date" in block
    )

    cli = shutil.which("semblance", path=str(Path(sys.executable).parent))
    if cli is None:
        raise RuntimeError("Install Semblance in the environment running this check.")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("MYPYPATH", None)
    with TemporaryDirectory() as directory:
        destination = Path(directory)
        destination.joinpath("app.py").write_text(starter, encoding="utf-8")
        destination.joinpath("reference_route.py").write_text(
            reference_route, encoding="utf-8"
        )
        destination.joinpath("test_app.py").write_text(test_source, encoding="utf-8")
        subprocess.run(
            [sys.executable, "-m", "mypy", "app.py", "reference_route.py"],
            cwd=destination,
            env=env,
            check=True,
        )
        for target in ("app:api", "reference_route:api"):
            subprocess.run(
                [cli, "validate", target], cwd=destination, env=env, check=True
            )
        subprocess.run(
            [cli, "export", "openapi", "app:api", "-o", "openapi.json"],
            cwd=destination,
            env=env,
            check=True,
        )
        schema = json.loads(
            destination.joinpath("openapi.json").read_text(encoding="utf-8")
        )
        assert "get" in schema["paths"]["/users"]
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "test_app.py"],
            cwd=destination,
            env=env,
            check=True,
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))

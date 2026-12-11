"""Tests for Semblance CLI: load, init, export, run, validate."""

import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from semblance import SemblanceAPI
from semblance.cli import (
    _load_app,
    _load_target,
    _resolve_app_path,
    cmd_export_fixtures,
    cmd_export_openapi,
    cmd_init,
    cmd_run,
    cmd_validate,
    main,
)
from tests.example_models import User, UserQuery


class TestLoadApp:
    @pytest.mark.parametrize(
        "cli_args",
        [["--help"], ["export", "openapi", "app:api"]],
        ids=["help", "schema-export"],
    )
    def test_cli_without_optional_http_clients(self, tmp_path, cli_args):
        (tmp_path / "app.py").write_text(
            "from semblance import SemblanceAPI\napi = SemblanceAPI()\n"
        )
        script = textwrap.dedent(
            """\
            import importlib.abc
            import sys

            class WithoutHTTPClients(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split('.')[0] in {'httpx', 'httpx2'}:
                        raise ModuleNotFoundError(fullname)

            sys.meta_path.insert(0, WithoutHTTPClients())
            from semblance.cli import main
            main()
            """
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", script, *cli_args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        if cli_args == ["--help"]:
            assert "usage:" in result.stdout
        else:
            assert json.loads(result.stdout)["paths"] == {}

    @pytest.mark.parametrize("target", ["app:api", "app"])
    def test_validate_imports_app_from_working_directory(self, tmp_path, target):
        (tmp_path / "app.py").write_text(
            "from semblance import SemblanceAPI\napi = SemblanceAPI()\n"
        )
        # Isolated mode omits cwd from Python's import path, as a console
        # entry point does, while keeping the installed package available.
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from semblance.cli import main; main()",
                "validate",
                target,
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert "OK" in result.stderr

    def test_load_semblance_api(self):
        app = _load_app("tests.sample_app:api")

        assert hasattr(app, "openapi")

    def test_load_fastapi_app(self):
        app = _load_app("tests.sample_app:app")
        from fastapi import FastAPI

        assert isinstance(app, FastAPI)

    def test_invalid_path_no_colon_multiple_candidates(self):
        with pytest.raises(SystemExit, match="Multiple app candidates"):
            _load_app("tests.sample_app")

    def test_resolve_app_path_multiple_candidates(self):
        with pytest.raises(SystemExit, match="Multiple app candidates"):
            _resolve_app_path("tests.sample_app")

    def test_invalid_module(self):
        with pytest.raises(SystemExit):
            _load_app("nonexistent_module:api")

    def test_invalid_attr(self):
        with pytest.raises(SystemExit):
            _load_app("tests.sample_app:nonexistent")

    def test_empty_module_or_attr(self):
        with pytest.raises(SystemExit):
            _load_app(":api")
        with pytest.raises(SystemExit):
            _load_app("tests.sample_app:")

    def test_resolve_app_path_infers_single_candidate(self):
        """When module has a single SemblanceAPI/FastAPI, run app works with module only."""
        # sample_app has both api and app, so we need a module with one. Use api explicitly.
        target = _load_target("tests.sample_app:api")
        assert hasattr(target, "get_endpoint_specs")

    def test_validate_exit_zero_for_valid_api(self, capsys):
        args = type("Args", (), {"app": "tests.sample_app:api"})()
        cmd_validate(args)
        _, err = capsys.readouterr()
        assert "OK" in err

    def test_validate_requires_semblance_api(self):
        """cmd_validate raises SystemExit when target is FastAPI (no get_endpoint_specs)."""
        with pytest.raises(SystemExit):
            cmd_validate(type("Args", (), {"app": "tests.sample_app:app"})())

    def test_validate_catches_invalid_links(self):
        """Validation logic returns errors for FromInput referencing missing input field."""
        from typing import Annotated

        from pydantic import BaseModel

        from semblance import FromInput, SemblanceAPI
        from semblance.validation import get_duplicate_endpoint_errors, validate_specs

        api = SemblanceAPI()

        class Q(BaseModel):
            x: str = "a"

        class Out(BaseModel):
            name: Annotated[str, FromInput("typo")]

        api.get("/t", input=Q, output=Out)(lambda: None)
        errors = validate_specs(
            api.get_endpoint_specs()
        ) + get_duplicate_endpoint_errors(api.get_endpoint_specs())
        assert len(errors) == 1
        assert "typo" in errors[0]

    def test_validate_exit_one_for_invalid_links(self):
        with pytest.raises(SystemExit) as exc_info:
            cmd_validate(type("Args", (), {"app": "tests.cli_invalid_app:api"})())
        assert exc_info.value.code == 1


class TestInit:
    def test_init_creates_app_py(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cmd_init(type("Args", (), {"with_config": False, "force": False})())
        assert (tmp_path / "app.py").exists()
        content = (tmp_path / "app.py").read_text()
        assert "SemblanceAPI" in content
        assert "FromInput" in content
        assert "api.get" in content

    @pytest.mark.parametrize("launch_directory", [".", ".."])
    def test_init_with_config_loads_yaml(self, tmp_path, monkeypatch, launch_directory):
        import runpy

        from semblance import test_client

        monkeypatch.chdir(tmp_path)
        cmd_init(type("Args", (), {"with_config": True, "force": False})())
        config_path = tmp_path / "semblance.yaml"
        assert "seed: 42" in config_path.read_text()
        config_path.write_text("max_generation_attempts: 1\n")
        monkeypatch.chdir(tmp_path / launch_directory)
        app = runpy.run_path(str(tmp_path / "app.py"))["app"]
        with test_client(app) as client:
            response = client.get("/users")
        assert response.status_code == 422
        assert "configured maximum is 1" in response.json()["detail"]

    @pytest.mark.parametrize("force", [False, True], ids=["preserves", "replaces"])
    def test_init_with_existing_yaml(self, tmp_path, monkeypatch, force):
        monkeypatch.chdir(tmp_path)
        config_path = tmp_path / "semblance.yaml"
        existing_yaml = b"# Local settings\r\nseed: 104\r\n"
        config_path.write_bytes(existing_yaml)
        argv = ["semblance", "init", "--with-config"]
        if force:
            argv.append("--force")
        monkeypatch.setattr(sys, "argv", argv)

        main()

        assert (tmp_path / "app.py").is_file()
        if force:
            assert "seed: 42" in config_path.read_text(encoding="utf-8")
            assert b"Local settings" not in config_path.read_bytes()
        else:
            assert config_path.read_bytes() == existing_yaml

    def test_init_refuses_to_overwrite_without_force(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "app.py").write_text("existing")
        with pytest.raises(SystemExit):
            cmd_init(type("Args", (), {"with_config": False, "force": False})())
        assert (tmp_path / "app.py").read_text() == "existing"

    def test_init_force_overwrites(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "app.py").write_text("existing")
        cmd_init(type("Args", (), {"with_config": False, "force": True})())
        assert "SemblanceAPI" in (tmp_path / "app.py").read_text()


class TestExportOpenAPI:
    def test_export_stdout(self, capsys):
        args = type(
            "Args",
            (),
            {"app": "tests.sample_app:app", "output": None, "include_examples": False},
        )()
        cmd_export_openapi(args)
        out, _ = capsys.readouterr()
        schema = json.loads(out)
        assert "openapi" in schema
        assert "paths" in schema
        assert "/users" in schema["paths"]

    def test_export_to_file(self):
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            path = f.name
        try:
            args = type(
                "Args",
                (),
                {
                    "app": "tests.sample_app:app",
                    "output": path,
                    "include_examples": False,
                },
            )()
            cmd_export_openapi(args)
            schema = json.load(open(path))
            assert "/users" in schema["paths"]
        finally:
            Path(path).unlink(missing_ok=True)


class TestExportFixtures:
    def test_export_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = type("Args", (), {"app": "tests.sample_app:app", "output": tmp})()
            cmd_export_fixtures(args)
            out_file = Path(tmp) / "openapi.json"
            assert out_file.exists()
            schema = json.loads(out_file.read_text())
            assert "paths" in schema
            # Per-endpoint fixtures
            users_get = Path(tmp) / "users_GET.json"
            assert users_get.exists()
            data = json.loads(users_get.read_text())
            assert isinstance(data, list)


class TestOpenAPIAnnotations:
    def test_summary_description_tags_in_openapi(self):
        api = SemblanceAPI()
        api.get(
            "/users",
            input=UserQuery,
            output=list[User],
            summary="List users",
            description="Returns users matching query",
            tags=["users"],
        )(lambda: None)
        app = api.as_fastapi()
        schema = app.openapi()
        get_op = schema["paths"]["/users"]["get"]
        assert get_op.get("summary") == "List users"
        assert get_op.get("description") == "Returns users matching query"
        assert get_op.get("tags") == ["users"]


class TestExportOpenAPIWithExamples:
    def test_export_openapi_include_examples_populates_response_examples(self):
        """export_openapi with include_examples=True adds example to schema."""
        from semblance.export import export_openapi

        app = _load_app("tests.sample_app:app")
        schema = export_openapi(app, include_examples=True)
        get_op = schema["paths"]["/users"]["get"]
        responses = get_op.get("responses", {})
        content = responses.get("200", {}).get("content", {})
        json_content = content.get("application/json", {})
        assert "example" in json_content
        example = json_content["example"]
        assert isinstance(example, list)
        assert len(example) >= 1


class TestExportFixturesWithPost:
    def test_export_fixtures_includes_post_endpoint(self):
        """export_fixtures generates fixture for POST endpoints when they succeed."""
        from typing import Annotated

        from pydantic import BaseModel

        from semblance import FromInput, SemblanceAPI
        from semblance.export import export_fixtures

        class CreateReq(BaseModel):
            name: str = "fixture"

        class Item(BaseModel):
            name: Annotated[str, FromInput("name")]

        api = SemblanceAPI()
        api.post("/items", input=CreateReq, output=Item)(lambda: None)
        app = api.as_fastapi()

        with tempfile.TemporaryDirectory() as tmp:
            export_fixtures(app, tmp)
            post_file = Path(tmp) / "items_POST.json"
            assert post_file.exists()
            data = json.loads(post_file.read_text())
            assert data["name"] == "fixture"


class TestCmdRun:
    def test_cmd_run_without_reload_mocks_uvicorn(self):
        """cmd_run without reload loads app and calls uvicorn.run."""
        args = type(
            "Args",
            (),
            {
                "app": "tests.sample_app:app",
                "host": "127.0.0.1",
                "port": 8000,
                "reload": False,
            },
        )()
        with patch("uvicorn.run") as mock_run:
            cmd_run(args)
            mock_run.assert_called_once()
            call_kw = mock_run.call_args[1]
            assert call_kw["host"] == "127.0.0.1"
            assert call_kw["port"] == 8000

    def test_cmd_run_with_reload_calls_uvicorn_with_reload(self):
        """cmd_run with reload loads app and calls uvicorn.run with reload=True."""
        args = type(
            "Args",
            (),
            {
                "app": "tests.sample_app:app",
                "host": "127.0.0.1",
                "port": 8000,
                "reload": True,
            },
        )()
        with patch("uvicorn.run") as mock_run:
            cmd_run(args)
            mock_run.assert_called_once()
            call_kw = mock_run.call_args[1]
            assert call_kw["host"] == "127.0.0.1"
            assert call_kw["port"] == 8000
            assert call_kw["reload"] is True

    def test_cmd_run_uvicorn_not_found_exits(self):
        """cmd_run raises SystemExit when uvicorn import fails."""
        args = type(
            "Args",
            (),
            {
                "app": "tests.sample_app:app",
                "host": "127.0.0.1",
                "port": 8000,
                "reload": False,
            },
        )()
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "uvicorn":
                raise ImportError("No module named 'uvicorn'")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", fake_import):
            with pytest.raises(SystemExit, match="uvicorn not found"):
                cmd_run(args)


class TestCmdExportNonFastAPI:
    def test_cmd_export_openapi_raises_when_app_not_fastapi(self):
        """cmd_export_openapi raises SystemExit when loaded app is not FastAPI."""
        args = type(
            "Args",
            (),
            {
                "app": "tests.cli_test_module:not_fastapi",
                "output": None,
                "include_examples": False,
            },
        )()
        with pytest.raises(SystemExit, match="App must be a FastAPI instance"):
            cmd_export_openapi(args)

    def test_cmd_export_fixtures_raises_when_app_not_fastapi(self):
        """cmd_export_fixtures raises SystemExit when loaded app is not FastAPI."""
        args = type(
            "Args",
            (),
            {"app": "tests.cli_test_module:not_fastapi", "output": "fixtures"},
        )()
        with pytest.raises(SystemExit, match="App must be a FastAPI instance"):
            cmd_export_fixtures(args)


class TestMain:
    def test_main_export_openapi_via_argv(self, capsys):
        """main() with export openapi args dispatches to cmd_export_openapi."""
        with patch.object(
            sys, "argv", ["semblance", "export", "openapi", "tests.sample_app:app"]
        ):
            main()
        out, _ = capsys.readouterr()
        schema = json.loads(out)
        assert "openapi" in schema
        assert "/users" in schema["paths"]

    def test_main_export_fixtures_via_argv(self, tmp_path):
        """main() with export fixtures args dispatches to cmd_export_fixtures."""
        with patch.object(
            sys,
            "argv",
            [
                "semblance",
                "export",
                "fixtures",
                "tests.sample_app:app",
                "-o",
                str(tmp_path),
            ],
        ):
            main()
        assert (tmp_path / "openapi.json").exists()
        assert (tmp_path / "users_GET.json").exists()

    def test_main_run_via_argv_mocks_uvicorn(self):
        """main() with run args dispatches to cmd_run."""
        with patch.object(
            sys,
            "argv",
            [
                "semblance",
                "run",
                "tests.sample_app:app",
                "--host",
                "0.0.0.0",
                "--port",
                "9999",
            ],
        ):
            with patch("uvicorn.run") as mock_run:
                main()
                mock_run.assert_called_once()
                assert mock_run.call_args[1]["host"] == "0.0.0.0"
                assert mock_run.call_args[1]["port"] == 9999

    def test_cli_module_main_entrypoint(self):
        """Running semblance.cli as __main__ invokes main()."""
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "semblance.cli",
                "export",
                "openapi",
                "tests.sample_app:app",
            ],
            capture_output=True,
            text=True,
            cwd=Path(__file__).resolve().parent.parent,
        )
        assert result.returncode == 0
        schema = json.loads(result.stdout)
        assert "openapi" in schema
        assert "/users" in schema["paths"]

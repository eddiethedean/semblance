"""Exercise device login with the pinned Databricks CLI in an isolated cache."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from semblance.oauth import DEVICE_GRANT
from semblance.oauth_http import OAuthDeviceConfig, OAuthLoginConfig, OAuthTestUser
from semblance_databricks import DatabricksMockConfig, OAuthClientCredentials

_VERIFY = "/device/verification"
_CLUSTERS = "/api/2.1/clusters/list"
_CLI_VERSION = "Databricks CLI v1.29.0"


def _run_cli(
    binary: Path, cache: Path, *args: str, include_stderr: bool = False
) -> str:
    docker = shutil.which("docker")
    assert docker, "Docker is required when SEMBLANCE_DATABRICKS_CLI is configured"
    image = os.environ.get("SEMBLANCE_DATABRICKS_CLI_IMAGE")
    platform_args = []
    if image is None:
        image = Path(__file__).with_name("device-cli-image.txt").read_text().strip()
        platform_args = ["--platform", "linux/amd64"]
    result = subprocess.run(
        [
            docker,
            "run",
            "--rm",
            *platform_args,
            "--network",
            "host",
            "--mount",
            f"type=bind,src={binary},dst=/opt/databricks,readonly",
            "--mount",
            f"type=bind,src={cache},dst=/root/.databricks",
            "--env",
            "DATABRICKS_AUTH_STORAGE=plaintext",
            "--env",
            "DATABRICKS_CONFIG_FILE=/root/.databricks/config",
            image,
            "/opt/databricks",
            *args,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr if include_stderr else result.stdout


@pytest.mark.sdk
def test_cli_device_sign_in_reaches_protected_workspace(
    serve_databricks, tmp_path
) -> None:
    configured_binary = os.environ.get("SEMBLANCE_DATABRICKS_CLI")
    if not configured_binary:
        pytest.skip("Set SEMBLANCE_DATABRICKS_CLI to the pinned Linux v1.29.0 binary")
    binary = Path(configured_binary).resolve(strict=True)
    cache = tmp_path / "cli-cache"
    cache.mkdir()
    assert _run_cli(binary, cache, "--version").strip() == _CLI_VERSION

    hostname = serve_databricks(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials(
                    "databricks-cli", grant_types=(DEVICE_GRANT, "refresh_token")
                ),
            ),
            oauth_login=OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker"),
            oauth_device=OAuthDeviceConfig(
                authorization_path="/oidc/v1/device/auth",
                verification_path=_VERIFY,
                confirmation_required=True,
                allowed_client_ids=("databricks-cli",),
            ),
        )
    )
    origin = f"http://{hostname}"
    with pytest.raises(HTTPError) as failure:
        urlopen(origin + _CLUSTERS, timeout=5)  # noqa: S310
    assert failure.value.code == 401

    login = (
        "auth",
        "login",
        "--host",
        origin,
        "--profile",
        "fixture",
        "--use-device-code",
        "--scopes",
        "all-apis,offline_access",
        "--timeout",
        "12s",
    )
    started = _run_cli(binary, cache, *login, include_stderr=True)
    assert origin + _VERIFY in started
    user_code = re.search(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b", started)
    assert user_code
    with urlopen(origin + _VERIFY, timeout=5) as page:  # noqa: S310
        cookie = page.headers["Set-Cookie"].split(";", 1)[0]
        transaction = re.search(
            r'name="transaction" value="([^"]+)"', page.read().decode()
        )
    assert transaction
    payload = urlencode(
        {
            "user_code": user_code.group(1),
            "subject": "alice",
            "decision": "allow",
            "transaction": transaction.group(1),
        }
    ).encode()
    approve = Request(
        origin + _VERIFY,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
    )
    with urlopen(approve, timeout=5) as result:  # noqa: S310
        confirmation = re.search(r"<code>([^<]+)</code>", result.read().decode())
    assert confirmation
    _run_cli(
        binary,
        cache,
        *login,
        "--user-code",
        user_code.group(1),
        "--confirmation-code",
        confirmation.group(1),
    )
    token = json.loads(_run_cli(binary, cache, "auth", "token", "--profile", "fixture"))
    clusters = Request(
        origin + _CLUSTERS, headers={"Authorization": f"Bearer {token['access_token']}"}
    )
    with urlopen(clusters, timeout=5) as response:  # noqa: S310
        assert json.load(response)["clusters"][0]["cluster_id"] == "0101-acme-0001"

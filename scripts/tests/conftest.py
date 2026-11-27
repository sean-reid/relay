import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import deploy_dashboard as deploy
import s3_server
from cloud_fixtures import s3_endpoint as s3_endpoint

DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


@pytest.fixture(scope="module")
def built() -> Path:
    dist = DASHBOARD / "dist"
    stamped = (dist / "sw.js").is_file() and deploy.STAMP.search((dist / "sw.js").read_text())
    if not stamped:
        if shutil.which("npm") is None:
            message = "npm is not installed, so the dashboard cannot be built"
            if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
                pytest.fail(message)
            pytest.skip(message)
        build = subprocess.run(
            ["npm", "run", "build"], cwd=DASHBOARD, capture_output=True, text=True, check=False
        )
        if build.returncode:
            tail = "\n".join((build.stderr or build.stdout).splitlines()[-20:])
            pytest.fail(f"npm run build failed with {build.returncode}:\n{tail}")
    return dist


@pytest.fixture
def dist(built: Path, tmp_path: Path) -> Path:
    shutil.copytree(built, tmp_path / "dist")
    return tmp_path / "dist"


@pytest.fixture
def bucket(s3_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("RELAY_AWS_ENDPOINT_S3", s3_endpoint)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", s3_server.ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", s3_server.SECRET_KEY)
    monkeypatch.setenv("AWS_DEFAULT_REGION", s3_server.REGION)
    client = s3_server.client_for(s3_endpoint)
    name = s3_server.make_bucket(client)
    yield name
    s3_server.drop_bucket(client, name)


@pytest.fixture
def client(s3_endpoint: str) -> Any:
    return s3_server.client_for(s3_endpoint)


@pytest.fixture
def outputs(bucket: str, tmp_path: Path) -> Path:
    values = {
        "api_url": "https://abc123.execute-api.eu-west-1.amazonaws.com",
        "auth_url": "https://relay.auth.eu-west-1.amazoncognito.com",
        "dashboard_client_id": "client123",
        "api_scopes": ["relay-api/runs:read", "relay-api/runs:write"],
        "dashboard_bucket": bucket,
        "dashboard_distribution_id": "E123",
    }
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps({k: {"value": v, "type": "string"} for k, v in values.items()}))
    return path

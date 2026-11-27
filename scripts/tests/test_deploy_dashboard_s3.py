import base64
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

import deploy_dashboard as deploy
import s3_server

pytestmark = pytest.mark.docker

DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


@pytest.fixture(scope="module")
def built() -> Path:
    dist = DASHBOARD / "dist"
    stamped = (dist / "sw.js").is_file() and deploy.STAMP.search((dist / "sw.js").read_text())
    if not stamped:
        if shutil.which("npm") is None and os.environ.get("RELAY_REQUIRE_DOCKER") != "1":
            pytest.skip("npm is not installed")
        subprocess.run(["npm", "run", "build"], cwd=DASHBOARD, check=True, capture_output=True)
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


def _deploy(outputs: Path, dist: Path, *flags: str) -> int:
    return deploy.main(["--outputs", str(outputs), "--dist", str(dist), *flags])


def _keys(client: Any, bucket: str) -> list[str]:
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
    return sorted(item["Key"] for page in pages for item in page.get("Contents", []))


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _summary(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out.strip().splitlines()[-1]


def test_a_first_run_uploads_every_file_with_its_headers(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _tree(dist)
    assert _deploy(outputs, dist) == 0
    assert _tree(dist) == before
    assert _keys(client, bucket) == sorted([*before, "config.json"])
    assert _summary(capsys) == f"{len(before) + 1} put, 0 skipped, 0 deleted"
    for key in _keys(client, bucket):
        head = client.head_object(Bucket=bucket, Key=key)
        assert head["CacheControl"] == deploy.cache_control(key)
        assert head["ContentType"] == deploy.content_type(key)
    assert client.head_object(Bucket=bucket, Key="assets/" + _asset(dist))["CacheControl"] == (
        "public, max-age=31536000, immutable"
    )


def _asset(dist: Path) -> str:
    return sorted(p.name for p in (dist / "assets").iterdir())[0]


def test_the_config_is_written_from_the_outputs(
    outputs: Path, dist: Path, bucket: str, client: Any
) -> None:
    assert _deploy(outputs, dist) == 0
    config = json.loads(client.get_object(Bucket=bucket, Key="config.json")["Body"].read())
    assert config == {
        "apiUrl": "https://abc123.execute-api.eu-west-1.amazonaws.com",
        "authUrl": "https://relay.auth.eu-west-1.amazoncognito.com",
        "clientId": "client123",
        "scopes": "openid email relay-api/runs:read relay-api/runs:write",
    }


def test_the_entry_file_lands_last(
    outputs: Path, dist: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy(outputs, dist) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[1] for line in lines[-5:-1]] == [
        "config.json",
        "manifest.webmanifest",
        "sw.js",
        "index.html",
    ]


def test_the_stored_checksum_matches_the_body(
    outputs: Path, dist: Path, bucket: str, client: Any
) -> None:
    assert _deploy(outputs, dist) == 0
    head = client.head_object(Bucket=bucket, Key="index.html", ChecksumMode="ENABLED")
    digest = hashlib.sha256((dist / "index.html").read_bytes()).digest()
    assert head["ChecksumSHA256"] == base64.b64encode(digest).decode()


def test_the_store_refuses_a_damaged_body(bucket: str, client: Any) -> None:
    wrong = base64.b64encode(hashlib.sha256(b"other").digest()).decode()
    with pytest.raises(ClientError):
        client.put_object(
            Bucket=bucket,
            Key="x.txt",
            Body=b"body",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=wrong,
        )


def test_a_second_run_uploads_nothing(
    outputs: Path, dist: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy(outputs, dist) == 0
    capsys.readouterr()
    assert _deploy(outputs, dist) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("0 put, ")


def test_a_changed_file_is_uploaded_alone(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy(outputs, dist) == 0
    capsys.readouterr()
    (dist / "icons" / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    assert _deploy(outputs, dist) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("put icons/icon.svg ")
    assert out.strip().splitlines()[-1].startswith("1 put, ")
    assert client.get_object(Bucket=bucket, Key="icons/icon.svg")["Body"].read().startswith(b"<svg")


def test_a_changed_header_is_uploaded_again(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy(outputs, dist) == 0
    client.copy_object(
        Bucket=bucket,
        Key="sw.js",
        CopySource={"Bucket": bucket, "Key": "sw.js"},
        MetadataDirective="REPLACE",
        CacheControl="max-age=60",
        ContentType="text/javascript; charset=utf-8",
    )
    capsys.readouterr()
    assert _deploy(outputs, dist) == 0
    assert _summary(capsys).startswith("1 put, ")
    assert client.head_object(Bucket=bucket, Key="sw.js")["CacheControl"] == "no-cache"


def test_prune_removes_a_stale_object_and_a_plain_run_does_not(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy(outputs, dist) == 0
    client.put_object(Bucket=bucket, Key="assets/stale-0000.js", Body=b"old")
    capsys.readouterr()
    assert _deploy(outputs, dist) == 0
    assert "assets/stale-0000.js" in _keys(client, bucket)
    assert _summary(capsys).endswith("0 deleted")
    assert _deploy(outputs, dist, "--prune") == 0
    assert "assets/stale-0000.js" not in _keys(client, bucket)
    assert "delete assets/stale-0000.js" in capsys.readouterr().out


def test_a_dry_run_changes_nothing(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    client.put_object(Bucket=bucket, Key="assets/stale-0000.js", Body=b"old")
    before = _tree(dist)
    assert _deploy(outputs, dist, "--dry-run", "--prune") == 0
    out = capsys.readouterr().out
    assert _keys(client, bucket) == ["assets/stale-0000.js"]
    assert _tree(dist) == before
    assert "put index.html (text/html; charset=utf-8, no-cache)" in out
    assert "delete assets/stale-0000.js" in out
    assert "dry run, nothing changed" in out


def test_an_unstamped_build_uploads_nothing(
    outputs: Path, dist: Path, bucket: str, client: Any
) -> None:
    (dist / "sw.js").write_text('const CACHE = "relay-shell-__BUILD_ID__";\n')
    assert _deploy(outputs, dist) == 2
    assert _keys(client, bucket) == []


def test_a_failed_upload_exits_1(outputs: Path, dist: Path, bucket: str, client: Any) -> None:
    client.delete_bucket(Bucket=bucket)
    assert _deploy(outputs, dist) == 1
    client.create_bucket(Bucket=bucket)

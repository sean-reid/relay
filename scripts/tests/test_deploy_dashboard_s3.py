import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import deploy_dashboard as deploy

pytestmark = pytest.mark.docker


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

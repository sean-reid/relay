import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest

import deploy_dashboard as deploy
from deploy_support import dist_with, outputs_json, write_json


def _run(tmp_path: Path, dist: Path, **changes: Any) -> int:
    outputs = write_json(tmp_path / "o.json", outputs_json(**changes))
    return deploy.main(["--outputs", str(outputs), "--dist", str(dist)])


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "RELAY_AWS_ENDPOINT_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.mark.parametrize(
    "name", ["AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_CLOUDFRONT"]
)
def test_an_ambient_endpoint_variable_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    monkeypatch.setenv(name, "http://127.0.0.1:1")
    assert _run(tmp_path, dist_with(tmp_path / "dist")) == 2
    assert capsys.readouterr().err.startswith(f"{name} is set")


def test_a_remote_s3_override_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_AWS_ENDPOINT_S3", "https://s3.eu-west-1.amazonaws.com")
    assert _run(tmp_path, dist_with(tmp_path / "dist")) == 2
    assert "RELAY_AWS_ENDPOINT_S3" in capsys.readouterr().err


def test_a_malformed_bucket_name_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, dist_with(tmp_path / "dist"), dashboard_bucket="Bad Bucket!") == 2
    assert "refused a value from the outputs" in capsys.readouterr().err


def test_a_symlink_is_refused_naming_the_path(tmp_path: Path) -> None:
    dist = dist_with(tmp_path / "dist")
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    (dist / "link.txt").symlink_to(outside)
    with pytest.raises(deploy.InputError, match=r"link\.txt is a symlink"):
        deploy.read_dist(dist)


def test_a_symlink_to_a_file_inside_dist_is_refused(tmp_path: Path) -> None:
    dist = dist_with(tmp_path / "dist")
    (dist / "copy.html").symlink_to(dist / "index.html")
    with pytest.raises(deploy.InputError, match=r"copy\.html is a symlink"):
        deploy.read_dist(dist)


def test_a_symlinked_directory_is_refused(tmp_path: Path) -> None:
    dist = dist_with(tmp_path / "dist")
    (dist / "more").symlink_to(tmp_path)
    with pytest.raises(deploy.InputError, match="more is a symlink"):
        deploy.read_dist(dist)


@pytest.mark.parametrize("name", ["font.otf", "LICENSE"])
def test_an_unknown_file_is_named(tmp_path: Path, name: str) -> None:
    dist = dist_with(tmp_path / "dist")
    (dist / "assets" / name).write_bytes(b"f")
    with pytest.raises(deploy.InputError, match=rf"assets/{name} has no known Content-Type"):
        deploy.read_dist(dist)


def test_the_cloudfront_client_ignores_configured_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def client(service: str, **options: Any) -> SimpleNamespace:
        seen.update(service=service, config=options["config"])
        return SimpleNamespace(create_invalidation=lambda **_: None)

    monkeypatch.setattr(boto3, "client", client)
    deploy.invalidate("E123")
    assert seen["service"] == "cloudfront"
    assert seen["config"].ignore_configured_endpoint_urls is True


def test_an_outputs_file_with_nothing_in_it_exits_2(tmp_path: Path) -> None:
    path = tmp_path / "o.json"
    path.write_text(json.dumps({}))
    assert deploy.main(["--outputs", str(path), "--dry-run"]) == 2


def test_the_default_client_ignores_a_configured_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    config.write_text("[default]\nendpoint_url = http://127.0.0.1:1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    assert "127.0.0.1" not in deploy.make_s3_client(None).meta.endpoint_url
    assert "amazonaws.com" in deploy.make_s3_client(None).meta.endpoint_url


def test_the_override_client_uses_the_loopback_endpoint() -> None:
    client = deploy.make_s3_client("http://127.0.0.1:9")
    assert client.meta.endpoint_url == "http://127.0.0.1:9"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_file_exits_2_naming_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = dist_with(tmp_path / "dist")
    locked = dist / "assets" / "index-AbC123.js"
    locked.chmod(0)
    try:
        assert _run(tmp_path, dist) == 2
    finally:
        locked.chmod(0o600)
    assert f"{locked} cannot be read" in capsys.readouterr().err

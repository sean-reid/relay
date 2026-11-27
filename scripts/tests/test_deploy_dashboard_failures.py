import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

import deploy_dashboard as deploy

pytestmark = pytest.mark.docker

ENTRY = ("index.html", "sw.js", "config.json", "manifest.webmanifest")


def denied() -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "Op")


class Wrapped:
    """The real client, except that a put or delete can fail for one key, or every body is damaged."""

    def __init__(
        self,
        real: Any,
        fail_put: str | None = None,
        fail_delete: str | None = None,
        damage: bool = False,
    ) -> None:
        self.real, self.fail_put, self.fail_delete, self.damage = (
            real,
            fail_put,
            fail_delete,
            damage,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def put_object(self, **options: Any) -> Any:
        if options["Key"] == self.fail_put:
            raise denied()
        if self.damage:
            options["Body"] = options["Body"] + b"!"
        return self.real.put_object(**options)

    def delete_object(self, **options: Any) -> Any:
        if options["Key"] == self.fail_delete:
            raise denied()
        return self.real.delete_object(**options)


@pytest.fixture
def invalidations(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def client(service: str, **_: Any) -> SimpleNamespace:
        assert service == "cloudfront"
        return SimpleNamespace(create_invalidation=lambda **kw: calls.append(kw))

    monkeypatch.setattr(boto3, "client", client)
    return calls


def _deploy(outputs: Path, dist: Path, *flags: str) -> int:
    return deploy.main(["--outputs", str(outputs), "--dist", str(dist), *flags])


def _keys(client: Any, bucket: str) -> list[str]:
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
    return sorted(item["Key"] for page in pages for item in page.get("Contents", []))


def _through(monkeypatch: pytest.MonkeyPatch, client: Any, override: bool = True) -> None:
    """Send the script's S3 calls through client; without override, the endpoint variable is unset."""
    monkeypatch.setattr(deploy, "make_s3_client", lambda endpoint: client)
    if not override:
        monkeypatch.delenv("RELAY_AWS_ENDPOINT_S3")


def test_a_failed_put_stops_before_the_entry_files(
    outputs: Path,
    dist: Path,
    bucket: str,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    invalidations: list[dict[str, Any]],
) -> None:
    assets = sorted(k for k in deploy.read_dist(dist) if k not in ENTRY)
    client.put_object(Bucket=bucket, Key="assets/stale-0000.js", Body=b"old")
    _through(monkeypatch, Wrapped(client, fail_put=assets[-1]), override=False)
    assert _deploy(outputs, dist, "--prune") == 1
    stored = _keys(client, bucket)
    assert not set(ENTRY) & set(stored)
    assert assets[-1] not in stored
    assert assets[0] in stored
    assert "assets/stale-0000.js" in stored
    assert invalidations == []


def test_the_script_sends_a_checksum_the_store_enforces(
    outputs: Path, dist: Path, bucket: str, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _through(monkeypatch, Wrapped(client, damage=True))
    assert _deploy(outputs, dist) == 1
    assert _keys(client, bucket) == []


def test_a_real_run_invalidates_once_per_run(
    outputs: Path,
    dist: Path,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    invalidations: list[dict[str, Any]],
) -> None:
    _through(monkeypatch, client, override=False)
    assert _deploy(outputs, dist) == 0
    assert len(invalidations) == 1
    assert invalidations[0]["DistributionId"] == "E123"
    batch = invalidations[0]["InvalidationBatch"]
    assert batch["CallerReference"].startswith("dashboard-")
    assert batch["Paths"] == deploy.invalidation_args("E123", "r")["InvalidationBatch"]["Paths"]
    assert _deploy(outputs, dist) == 0
    assert len(invalidations) == 2


def test_the_invalidation_comes_between_the_uploads_and_the_deletes(
    outputs: Path,
    dist: Path,
    bucket: str,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    invalidations: list[dict[str, Any]],
) -> None:
    client.put_object(Bucket=bucket, Key="assets/stale-0000.js", Body=b"old")
    _through(monkeypatch, client, override=False)
    assert _deploy(outputs, dist, "--prune") == 0
    lines = capsys.readouterr().out.splitlines()
    kinds = [line.split()[0] for line in lines[:-1]]
    assert kinds[-3:] == ["put", "invalidated", "delete"]
    assert kinds.count("invalidated") == 1


@pytest.mark.parametrize("flags", [["--no-invalidate"], ["--dry-run"]])
def test_no_invalidation_with_the_flag_or_a_dry_run(
    outputs: Path,
    dist: Path,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    invalidations: list[dict[str, Any]],
    flags: list[str],
) -> None:
    _through(monkeypatch, client, override=False)
    assert _deploy(outputs, dist, *flags) == 0
    assert invalidations == []


def test_no_invalidation_with_an_s3_endpoint_override(
    outputs: Path, dist: Path, invalidations: list[dict[str, Any]]
) -> None:
    assert _deploy(outputs, dist) == 0
    assert invalidations == []


def test_an_unknown_extension_exits_2_with_nothing_uploaded(
    outputs: Path, dist: Path, bucket: str, client: Any
) -> None:
    (dist / "assets" / "font.otf").write_bytes(b"f")
    assert _deploy(outputs, dist) == 2
    assert _keys(client, bucket) == []


def test_a_symlink_exits_2_with_nothing_uploaded(
    outputs: Path, dist: Path, bucket: str, client: Any, tmp_path: Path
) -> None:
    (dist / "notes.txt").symlink_to(tmp_path / "outside.txt")
    assert _deploy(outputs, dist) == 2
    assert _keys(client, bucket) == []


def test_a_listing_over_a_thousand_keys_is_read_in_full(
    outputs: Path, dist: Path, bucket: str, client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = [f"assets/stale-{n:04d}.js" for n in range(1100)]
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda k: client.put_object(Bucket=bucket, Key=k, Body=b"o"), stale))
    assert _deploy(outputs, dist, "--prune") == 0
    assert capsys.readouterr().out.strip().endswith("1100 deleted")
    assert not set(stale) & set(_keys(client, bucket))
    assert json.loads(client.get_object(Bucket=bucket, Key="config.json")["Body"].read())


def test_a_failed_put_names_the_error_code_and_nothing_else(
    outputs: Path,
    dist: Path,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = sorted(k for k in deploy.read_dist(dist) if k not in ENTRY)[0]
    _through(monkeypatch, Wrapped(client, fail_put=first))
    assert _deploy(outputs, dist) == 1
    captured = capsys.readouterr()
    assert f"failed {first}: ClientError AccessDenied" in captured.err
    assert "secret detail" not in captured.err + captured.out
    assert captured.out.strip().endswith("0 put, 0 skipped, 0 deleted")


def test_a_failed_invalidation_skips_the_deletes(
    outputs: Path,
    dist: Path,
    bucket: str,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(**_: Any) -> None:
        raise denied()

    monkeypatch.setattr(
        boto3, "client", lambda *a, **kw: SimpleNamespace(create_invalidation=refuse)
    )
    client.put_object(Bucket=bucket, Key="assets/stale-0000.js", Body=b"old")
    _through(monkeypatch, client, override=False)
    assert _deploy(outputs, dist, "--prune") == 1
    captured = capsys.readouterr()
    assert "uploads landed, invalidation failed: ClientError AccessDenied" in captured.err
    assert "secret detail" not in captured.err
    assert captured.out.strip().endswith(", 0 skipped, 0 deleted")
    assert "assets/stale-0000.js" in _keys(client, bucket)
    assert "index.html" in _keys(client, bucket)


def test_a_failed_delete_reports_how_many_ran(
    outputs: Path,
    dist: Path,
    bucket: str,
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("a", "b", "c"):
        client.put_object(Bucket=bucket, Key=f"assets/stale-{name}.js", Body=b"old")
    _through(monkeypatch, Wrapped(client, fail_delete="assets/stale-b.js"))
    assert _deploy(outputs, dist, "--prune") == 1
    captured = capsys.readouterr()
    assert "failed assets/stale-b.js: ClientError AccessDenied" in captured.err
    assert captured.out.strip().endswith(", 1 deleted")
    assert _keys(client, bucket).count("assets/stale-a.js") == 0
    assert "assets/stale-c.js" in _keys(client, bucket)

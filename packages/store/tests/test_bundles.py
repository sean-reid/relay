"""Kept bundles read back as written, on the file store and on S3."""

import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.awsrequest import AWSResponse

import s3_server
from relay_domain.tasks import KeptBundle
from relay_store.bundles import (
    MAX_LOG_BYTES,
    BundleDamagedError,
    Bundles,
    FileBundles,
    S3Bundles,
    attempt_bundle_name,
    bundle_name,
)
from relay_store.errors import StoreError
from relay_store.scratch import Scratch

RUN = "11111111-2222-4333-8444-555555555555"


class _Raw(io.BytesIO):
    def stream(self, *args: Any, **kwargs: Any) -> Iterator[bytes]:
        yield self.read()


@pytest.fixture(params=["file", "s3"])
def bundles(request: pytest.FixtureRequest, tmp_path: Path) -> Bundles:
    if request.param == "file":
        return FileBundles(Scratch(tmp_path / "root"))
    endpoint: str = request.getfixturevalue("s3_endpoint")
    bucket: str = request.getfixturevalue("evidence_bucket")
    return S3Bundles(bucket, s3_server.client_for(endpoint))


def corrupt(bundles: Bundles, task: str, data: bytes) -> None:
    """Replace the stored bytes of a task's bundle, behind the store's back."""
    if isinstance(bundles, FileBundles):
        (bundles.scratch.run_directory(RUN) / bundle_name(task)).write_bytes(data)
    else:
        assert isinstance(bundles, S3Bundles)
        bundles.client.put_object(
            Bucket=bundles.bucket, Key=f"bundles/{RUN}/{task}.bundle", Body=data
        )


def test_a_kept_bundle_reads_back_byte_for_byte(bundles: Bundles, tmp_path: Path) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"bundle bytes\n" * 1000)
    kept = bundles.keep(RUN, "api", source)
    assert kept.name == bundle_name("api")
    assert kept.size == 13000
    target = tmp_path / "out" / "api.bundle"
    assert bundles.fetch(RUN, kept, target)
    assert target.read_bytes() == source.read_bytes()


def test_keeping_a_task_again_replaces_its_bundle(bundles: Bundles, tmp_path: Path) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"first")
    bundles.keep(RUN, "api", source)
    source.write_bytes(b"second")
    kept = bundles.keep(RUN, "api", source)
    target = tmp_path / "out.bundle"
    assert bundles.fetch(RUN, kept, target)
    assert target.read_bytes() == b"second"


def test_a_task_with_no_bundle_fetches_false_and_leaves_no_file(
    bundles: Bundles, tmp_path: Path
) -> None:
    kept = KeptBundle(name=bundle_name("none"), size=1, sha256="a" * 64)
    target = tmp_path / "out" / "none.bundle"
    assert not bundles.fetch(RUN, kept, target)
    assert not target.exists()
    assert list((tmp_path / "out").glob("*")) == []


@pytest.mark.parametrize("damage", [b"other bytes, other size", b"x" * 5000])
def test_stored_bytes_that_are_not_the_ones_kept_fail_the_fetch(
    bundles: Bundles, tmp_path: Path, damage: bytes
) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"y" * 5000)
    kept = bundles.keep(RUN, "api", source)
    corrupt(bundles, "api", damage)
    target = tmp_path / "out" / "api.bundle"
    with pytest.raises(BundleDamagedError):
        bundles.fetch(RUN, kept, target)
    assert not target.exists()
    assert list((tmp_path / "out").glob("*")) == []


def test_ids_and_names_that_are_not_a_run_and_a_task_are_refused(
    bundles: Bundles, tmp_path: Path
) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"x")
    with pytest.raises(StoreError):
        bundles.keep(RUN, "../escape", source)
    kept = bundles.keep(RUN, "api", source)
    with pytest.raises(StoreError):
        bundles.fetch("../run", kept, tmp_path / "out.bundle")
    with pytest.raises(StoreError):
        bundles.fetch(RUN, kept.model_copy(update={"name": "bundles/../x.bundle"}), tmp_path / "o")


def test_an_attempt_and_a_task_of_the_same_name_keep_separate_bundles(
    bundles: Bundles, tmp_path: Path
) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"the task")
    task = bundles.keep(RUN, "api-2", source)
    source.write_bytes(b"the attempt")
    attempt = bundles.keep_attempt(RUN, "api-2", source)
    assert attempt.name == attempt_bundle_name("api-2")
    assert task.name != attempt.name
    for kept, expected in ((task, b"the task"), (attempt, b"the attempt")):
        target = tmp_path / "out" / f"{kept.sha256}.bundle"
        assert bundles.fetch(RUN, kept, target)
        assert target.read_bytes() == expected


def test_damaged_attempt_bytes_fail_the_fetch_and_a_bad_id_is_refused(
    bundles: Bundles, tmp_path: Path
) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"z" * 3000)
    kept = bundles.keep_attempt(RUN, "api-1", source)
    if isinstance(bundles, FileBundles):
        (bundles.scratch.run_directory(RUN) / kept.name).write_bytes(b"other")
    else:
        assert isinstance(bundles, S3Bundles)
        bundles.client.put_object(
            Bucket=bundles.bucket, Key=f"bundles/{RUN}/attempts/api-1.bundle", Body=b"other"
        )
    with pytest.raises(BundleDamagedError):
        bundles.fetch(RUN, kept, tmp_path / "out.bundle")
    assert not (tmp_path / "out.bundle").exists()
    with pytest.raises(StoreError):
        bundles.keep_attempt(RUN, "api", source)
    with pytest.raises(StoreError):
        bundles.fetch(
            RUN, kept.model_copy(update={"name": "bundles/attempts/../x.bundle"}), tmp_path / "o"
        )


def test_a_check_log_reads_back_and_a_missing_or_oversized_one_is_refused(
    bundles: Bundles, tmp_path: Path
) -> None:
    assert bundles.fetch_log(RUN, "api-1", "unit") is None
    bundles.keep_log(RUN, "api-1", "unit", b"first\n")
    bundles.keep_log(RUN, "api-1", "unit", b"second\n")
    assert bundles.fetch_log(RUN, "api-1", "unit") == b"second\n"
    assert bundles.fetch_log(RUN, "api-1", "other") is None
    assert bundles.fetch_log(RUN, "api-2", "unit") is None
    with pytest.raises(StoreError):
        bundles.keep_log(RUN, "api-1", "unit", b"x" * (MAX_LOG_BYTES + 1))
    with pytest.raises(StoreError):
        bundles.keep_log(RUN, "api-1", "../unit", b"x")
    with pytest.raises(StoreError):
        bundles.fetch_log("../run", "api-1", "unit")


def test_a_throttled_upload_is_retried_and_lands(
    s3_endpoint: str, evidence_bucket: str, tmp_path: Path
) -> None:
    store = S3Bundles(evidence_bucket, s3_server.client_for(s3_endpoint))
    calls: list[str] = []

    def throttle(request: Any, **_: Any) -> AWSResponse | None:
        calls.append(request.url)
        if len(calls) > 1:
            return None
        body = b"<Error><Code>SlowDown</Code><Message>slow</Message></Error>"
        return AWSResponse(
            "http://bucket",
            503,
            {"Content-Length": str(len(body))},  # type: ignore[arg-type]
            _Raw(body),
        )

    store.client.meta.events.register(
        "before-send.s3.PutObject",
        throttle,  # type: ignore[arg-type]
    )
    source = tmp_path / "in.bundle"
    source.write_bytes(b"after one refusal")
    kept = store.keep(RUN, "api", source)
    assert len(calls) == 2
    target = tmp_path / "out.bundle"
    assert store.fetch(RUN, kept, target)
    assert target.read_bytes() == b"after one refusal"


def test_held_out_detail_reads_back_apart_from_the_logs(bundles: Bundles) -> None:
    assert bundles.fetch_held(RUN, "api-1") is None
    bundles.keep_held(RUN, "api-1", b'{"unit": ["a"]}')
    bundles.keep_held(RUN, "api-1", b'{"unit": ["b"]}')
    assert bundles.fetch_held(RUN, "api-1") == b'{"unit": ["b"]}'
    assert bundles.fetch_held(RUN, "api-2") is None
    assert bundles.fetch_log(RUN, "api-1", "unit") is None
    with pytest.raises(StoreError):
        bundles.keep_held(RUN, "api-1", b"x" * (MAX_LOG_BYTES + 1))
    with pytest.raises(StoreError):
        bundles.fetch_held("../run", "api-1")

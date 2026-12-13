"""Kept bundles read back as written, on the file store and on S3."""

from pathlib import Path

import pytest

import s3_server
from relay_store.bundles import Bundles, FileBundles, S3Bundles, bundle_name
from relay_store.errors import StoreError
from relay_store.scratch import Scratch

RUN = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(params=["file", "s3"])
def bundles(request: pytest.FixtureRequest, tmp_path: Path) -> Bundles:
    if request.param == "file":
        return FileBundles(Scratch(tmp_path / "root"))
    endpoint: str = request.getfixturevalue("s3_endpoint")
    bucket: str = request.getfixturevalue("evidence_bucket")
    return S3Bundles(bucket, s3_server.client_for(endpoint))


def test_a_kept_bundle_reads_back_byte_for_byte(bundles: Bundles, tmp_path: Path) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"bundle bytes\n" * 1000)
    assert bundles.keep(RUN, "api", source) == bundle_name("api")
    target = tmp_path / "out" / "api.bundle"
    assert bundles.fetch(RUN, "api", target)
    assert target.read_bytes() == source.read_bytes()


def test_keeping_a_task_again_replaces_its_bundle(bundles: Bundles, tmp_path: Path) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"first")
    bundles.keep(RUN, "api", source)
    source.write_bytes(b"second")
    bundles.keep(RUN, "api", source)
    target = tmp_path / "out.bundle"
    assert bundles.fetch(RUN, "api", target)
    assert target.read_bytes() == b"second"


def test_a_task_with_no_bundle_fetches_false_and_leaves_no_file(
    bundles: Bundles, tmp_path: Path
) -> None:
    target = tmp_path / "out" / "none.bundle"
    assert not bundles.fetch(RUN, "none", target)
    assert not target.exists()
    assert list((tmp_path / "out").glob("*")) == []


def test_ids_that_are_not_a_run_and_a_task_are_refused(bundles: Bundles, tmp_path: Path) -> None:
    source = tmp_path / "in.bundle"
    source.write_bytes(b"x")
    with pytest.raises(StoreError):
        bundles.keep(RUN, "../escape", source)
    with pytest.raises(StoreError):
        bundles.fetch("../run", "api", tmp_path / "out.bundle")

import hashlib
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

import relay_store.s3
import s3_server
from bundle_fixture import COMMIT, Bundle
from relay_domain.hashing import manifest_hash
from relay_store.local import StoreError, UploadError
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker


def _keys(s3: S3Inputs, prefix: str = "") -> list[str]:
    pages = s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket, Prefix=prefix)
    return sorted(item["Key"] for page in pages for item in page.get("Contents", []))


def _stamps(s3: S3Inputs, prefix: str) -> list[tuple[str, str, object]]:
    pages = s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket, Prefix=prefix)
    return [
        (item["Key"], item["ETag"], item["LastModified"])
        for page in pages
        for item in page.get("Contents", [])
    ]


def _expected_keys(bundle: Bundle) -> list[str]:
    content = bundle.index().content_sha256
    return sorted(
        [f"inputs/{content}/{name}" for name in ("bundle.json", "manifest.json")]
        + [f"inputs/{content}/files/{path}" for path in bundle.files]
    )


def _overwrite(s3: S3Inputs, key: str, data: bytes) -> None:
    s3.client.put_object(Bucket=s3.bucket, Key=key, Body=data)


def test_the_client_is_bound_to_the_local_endpoint(s3: S3Inputs, s3_endpoint: str) -> None:
    assert s3.client.meta.endpoint_url == s3_endpoint
    assert s3_endpoint.startswith("http://127.0.0.1:")
    assert os.environ["AWS_CONFIG_FILE"] == os.environ["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null"
    assert "AWS_PROFILE" not in os.environ


@pytest.mark.parametrize("endpoint", ["https://s3.eu-west-1.amazonaws.com", "http://10.0.0.5:9000"])
def test_a_remote_endpoint_is_refused(endpoint: str) -> None:
    with pytest.raises(ValueError, match="not a local endpoint"):
        s3_server.client_for(endpoint)


def test_a_verified_upload_is_kept_under_its_content_hash(s3: S3Inputs, bundle: Bundle) -> None:
    index = s3.finalize(bundle.upload(s3))
    assert s3.index(index.content_sha256) == index == bundle.index()
    for path, data in bundle.files.items():
        stored = s3.input_file(index.content_sha256, path)
        assert stored == s3.cache / index.content_sha256 / "files" / path
        assert stored.read_bytes() == data
        assert stored.stat().st_mode & 0o222 == 0
    manifest = s3.manifest(index.content_sha256)
    assert manifest_hash(manifest) == index.manifest_sha256
    kept = s3.client.get_object(
        Bucket=s3.bucket, Key=f"inputs/{index.content_sha256}/manifest.json"
    )
    assert kept["Body"].read().count(b"\n") == 1
    assert _keys(s3) == _expected_keys(bundle)


def test_stored_files_carry_the_checksum_the_service_verified(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    key = f"inputs/{content}/files/brief.md"
    head = s3.client.head_object(Bucket=s3.bucket, Key=key, ChecksumMode="ENABLED")
    assert "ChecksumSHA256" in head


def test_bytes_that_differ_from_the_declaration_are_refused(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = s3.open_upload(bundle.index())
    with pytest.raises(UploadError, match=r"brief\.md does not match the bundle index"):
        s3.put(upload_id, "brief.md", io.BytesIO(b"# Goal\n\nSomething else.\n"))
    with pytest.raises(UploadError, match=r"extra\.txt is not in the bundle index"):
        s3.put(upload_id, "extra.txt", io.BytesIO(b"x"))
    assert _keys(s3) == [f"uploads/{upload_id}/bundle.json"]


def test_an_incomplete_upload_is_not_kept(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = s3.open_upload(bundle.index())
    for path, data in bundle.files.items():
        if path not in ("brief.md", "attachments/notes.pdf"):
            s3.put(upload_id, path, io.BytesIO(data))
    with pytest.raises(UploadError) as refused:
        s3.finalize(upload_id)
    assert refused.value.problems == [
        "attachments/notes.pdf was not uploaded",
        "brief.md was not uploaded",
    ]
    assert _keys(s3) == []
    with pytest.raises(StoreError, match="no upload"):
        s3.finalize(upload_id)


def test_an_object_altered_after_upload_is_caught_at_finalize(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3)
    _overwrite(s3, f"uploads/{upload_id}/files/brief.md", b"swapped\n")
    _overwrite(s3, f"uploads/{upload_id}/files/planted.sh", b"#!/bin/sh\n")
    with pytest.raises(UploadError) as refused:
        s3.finalize(upload_id)
    assert refused.value.problems == [
        "brief.md does not match the bundle index",
        "planted.sh is not in the bundle index",
    ]
    assert _keys(s3) == []


def _edit_source(bundle: Bundle, **changes: object) -> None:
    source = json.loads(bundle.files["source.json"]) | changes
    bundle.files["source.json"] = json.dumps(source).encode()


def test_a_consistent_index_over_inconsistent_contents_is_refused(
    s3: S3Inputs, bundle: Bundle
) -> None:
    other = "2" * 40
    _edit_source(bundle, commit=other, base_commit=other, source_bundle_sha256="0" * 64)
    extra = {"id": "error-type", "summary": "Result or panic?", "status": "open"}
    bundle.files["decisions.jsonl"] += json.dumps(extra).encode() + b"\n"
    bundle.files["context.json"] = json.dumps(
        {"schema_version": "1.0", "tasks": {"other-task": []}}
    ).encode()
    bundle.files["notes.txt"] = b"stray\n"
    del bundle.files["brief.md"]
    with pytest.raises(UploadError) as refused:
        s3.finalize(bundle.upload(s3))
    assert refused.value.problems == [
        "context names unknown task other-task",
        "brief.md is not in the bundle",
        "decision error-type is still open: Result or panic?",
        f"source.json records commit {other}, run.yaml names {COMMIT}",
        "source.bundle does not have the hash source.json records",
        "notes.txt is not part of a bundle",
    ]
    assert _keys(s3) == []


def test_an_index_with_another_manifest_hash_is_refused(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3, bundle.index(manifest_sha256="0" * 64))
    with pytest.raises(UploadError, match="does not have the manifest hash the index records"):
        s3.finalize(upload_id)
    assert _keys(s3) == []


def test_an_unreadable_manifest_is_refused(s3: S3Inputs, bundle: Bundle) -> None:
    bundle.files["run.yaml"] = b"schema_version: [unclosed\n"
    upload_id = bundle.upload(s3, bundle.index(manifest_sha256="0" * 64))
    with pytest.raises(UploadError, match=r"^run\.yaml: "):
        s3.finalize(upload_id)


def test_the_same_content_uploaded_twice_is_kept_once(s3: S3Inputs, bundle: Bundle) -> None:
    first = bundle.store_in(s3)
    kept = _stamps(s3, "inputs/")
    assert bundle.store_in(s3) == first
    assert _stamps(s3, "inputs/") == kept
    assert _keys(s3) == _expected_keys(bundle)


def test_different_bytes_under_an_existing_revision_are_refused(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    kept = _stamps(s3, "inputs/")
    upload_id = s3.open_upload(bundle.index())
    for path, data in bundle.files.items():
        s3.put(upload_id, path, io.BytesIO(data))
    _overwrite(s3, f"uploads/{upload_id}/files/brief.md", b"# Goal\n\nSomething else.\n")
    with pytest.raises(UploadError, match=r"brief\.md does not match the bundle index"):
        s3.finalize(upload_id)
    assert _stamps(s3, "inputs/") == kept
    assert s3.input_file(content, "brief.md").read_bytes() == bundle.files["brief.md"]


def test_a_different_index_already_kept_under_the_revision_is_refused(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    upload_id = bundle.upload(s3)
    marker = f"inputs/{content}/bundle.json"
    planted = json.loads(s3.client.get_object(Bucket=s3.bucket, Key=marker)["Body"].read())
    planted["manifest_sha256"] = "0" * 64
    _overwrite(s3, marker, json.dumps(planted).encode())
    with pytest.raises(StoreError, match="different inputs are already kept"):
        s3.finalize(upload_id)


def test_a_file_over_the_multipart_threshold_round_trips(s3: S3Inputs, bundle: Bundle) -> None:
    big = os.urandom(20 << 20) + b"tail"
    bundle.files["attachments/big.bin"] = big
    index = s3.finalize(bundle.upload(s3))
    key = f"inputs/{index.content_sha256}/files/attachments/big.bin"
    stored = s3.client.head_object(Bucket=s3.bucket, Key=key)
    assert stored["ContentLength"] == len(big)
    assert "-" in stored["ETag"]
    path = s3.input_file(index.content_sha256, "attachments/big.bin")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(big).hexdigest()


def test_eight_concurrent_stores_of_one_revision_end_in_one_complete_revision(
    s3: S3Inputs, bundle: Bundle
) -> None:
    uploads = [bundle.upload(s3) for _ in range(8)]
    start = threading.Barrier(8)

    def finalize(upload_id: str) -> str:
        start.wait()
        return s3.finalize(upload_id).content_sha256

    with ThreadPoolExecutor(max_workers=8) as pool:
        contents = list(pool.map(finalize, uploads))
    content = bundle.index().content_sha256
    assert set(contents) == {content}
    assert _keys(s3) == _expected_keys(bundle)
    for path, data in bundle.files.items():
        assert s3.input_file(content, path).read_bytes() == data
    assert manifest_hash(s3.manifest(content)) == bundle.index().manifest_sha256


class InterruptedWriteError(Exception):
    pass


def _interrupt_at_the_marker(params: dict[str, Any], **_: object) -> None:
    url: str = params["url"]
    if "/inputs/" in url and url.endswith("/bundle.json"):
        raise InterruptedWriteError


def test_a_store_interrupted_before_the_marker_leaves_no_visible_revision(
    s3: S3Inputs, bundle: Bundle
) -> None:
    upload_id = bundle.upload(s3)
    content = bundle.index().content_sha256
    events = s3.client.meta.events
    events.register("before-call.s3.PutObject", _interrupt_at_the_marker)
    try:
        with pytest.raises(InterruptedWriteError):
            s3.finalize(upload_id)
    finally:
        events.unregister("before-call.s3.PutObject", _interrupt_at_the_marker)

    assert f"inputs/{content}/files/brief.md" in _keys(s3)
    with pytest.raises(StoreError, match=f"no inputs {content}"):
        s3.index(content)
    with pytest.raises(StoreError, match=f"no inputs {content}"):
        s3.manifest(content)
    with pytest.raises(StoreError, match="no inputs"):
        s3.input_file(content, "brief.md")

    assert s3.finalize(upload_id) == bundle.index()
    assert _keys(s3) == _expected_keys(bundle)
    assert s3.input_file(content, "brief.md").read_bytes() == bundle.files["brief.md"]


def test_a_tampered_input_object_is_refused_on_read(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    _overwrite(s3, f"inputs/{content}/files/brief.md", b"# Goal\n\nSomething else.\n")
    with pytest.raises(StoreError, match=r"brief\.md under .* does not match its index"):
        s3.input_file(content, "brief.md")
    assert not (s3.cache / content / "files" / "brief.md").exists()
    assert s3.input_file(content, "context.json").read_bytes() == bundle.files["context.json"]


def test_a_cached_file_that_was_changed_is_fetched_again(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    cached = s3.input_file(content, "brief.md")
    cached.chmod(0o644)
    cached.write_bytes(b"swapped\n")
    assert s3.input_file(content, "brief.md").read_bytes() == bundle.files["brief.md"]


def test_a_tampered_manifest_or_index_is_refused_on_read(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    _overwrite(s3, f"inputs/{content}/manifest.json", b"{}")
    with pytest.raises(StoreError, match=r"manifest .* is damaged"):
        s3.manifest(content)
    other = Bundle()
    other.files["brief.md"] += b"\nMore.\n"
    _overwrite(s3, f"inputs/{content}/bundle.json", other.index().model_dump_json().encode())
    with pytest.raises(StoreError, match="describes other inputs"):
        s3.index(content)
    _overwrite(s3, f"inputs/{content}/bundle.json", b"{")
    with pytest.raises(StoreError, match="index is damaged"):
        s3.index(content)


def test_ids_and_hashes_are_checked_before_they_reach_a_key(s3: S3Inputs) -> None:
    for bad in ("", "../inputs", "x" * 32, "A" * 32):
        s3.abandon(bad)
        with pytest.raises(StoreError, match="no upload"):
            s3.finalize(bad)
        with pytest.raises(StoreError, match="no upload"):
            s3.put(bad, "brief.md", io.BytesIO(b""))
        with pytest.raises(StoreError, match="no inputs"):
            s3.index(bad)
    s3.abandon("0" * 32)


def test_abandoning_twice_is_harmless(s3: S3Inputs, bundle: Bundle) -> None:
    kept = bundle.store_in(s3)
    upload_id = bundle.upload(s3)
    assert _keys(s3, f"uploads/{upload_id}/")
    s3.abandon(upload_id)
    s3.abandon(upload_id)
    assert _keys(s3, "uploads/") == []
    assert s3.index(kept) == bundle.index()


def test_a_path_outside_the_inputs_cannot_be_read(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    for path in ("nope.txt", "../bundle.json"):
        with pytest.raises(StoreError, match="is not among the inputs"):
            s3.input_file(content, path)


def test_listings_past_one_page_are_read_whole(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3)
    prefix = f"uploads/{upload_id}/files/extra/"
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda n: _overwrite(s3, f"{prefix}{n:04}", b"x"), range(1100)))
    with pytest.raises(UploadError) as refused:
        s3.finalize(upload_id)
    assert len(refused.value.problems) == 1100
    assert _keys(s3) == []


def test_old_leftovers_are_swept_and_fresh_ones_are_not(
    s3: S3Inputs, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = bundle.store_in(s3)
    stale = bundle.upload(s3)
    time.sleep(2.1)
    fresh = bundle.upload(s3)
    monkeypatch.setattr(relay_store.s3, "LEFTOVER_SECONDS", 2)
    bundle.upload(s3)
    assert _keys(s3, f"uploads/{stale}/") == []
    assert _keys(s3, f"uploads/{fresh}/")
    assert s3.index(content) == bundle.index()

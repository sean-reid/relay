import hashlib
import io
import json
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

import pytest

import relay_store.s3
import s3_server
from bundle_fixture import COMMIT, Bundle
from relay_domain.hashing import manifest_hash
from relay_store.errors import StoreError, StoreUnavailableError, UploadError
from relay_store.local import LEFTOVER_SECONDS
from relay_store.s3 import S3Inputs
from relay_store.s3_errors import ObjectMissingError, PreconditionError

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


def _sweep_clock_between(monkeypatch: pytest.MonkeyPatch, boundary: float) -> None:
    """Puts the sweep cutoff 1.5s before boundary: 0.5s clear of whole-second LastModified stamps."""
    monkeypatch.setattr(relay_store.s3, "_now", lambda: boundary + LEFTOVER_SECONDS - 1.5)
    monkeypatch.setattr(relay_store.s3, "SWEEP_INTERVAL", 0)


def test_old_leftovers_are_swept_and_fresh_ones_are_not(
    s3: S3Inputs, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = bundle.store_in(s3)
    stale = bundle.upload(s3)
    time.sleep(2)
    boundary = time.time()
    fresh = bundle.upload(s3)
    _sweep_clock_between(monkeypatch, boundary)
    bundle.upload(s3)
    assert _keys(s3, f"uploads/{stale}/") == []
    assert _keys(s3, f"uploads/{fresh}/")
    assert _keys(s3, "inputs/") == _expected_keys(bundle)
    assert s3.index(content) == bundle.index()


def test_the_sweep_runs_once_an_interval(
    s3: S3Inputs, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle.upload(s3)
    listed = _record(s3, "ListObjectsV2")
    bundle.upload(s3)
    bundle.upload(s3)
    assert listed == []
    monkeypatch.setattr(relay_store.s3, "SWEEP_INTERVAL", 0)
    bundle.upload(s3)
    assert len(listed) == 1


def _hook(s3: S3Inputs, operation: str, handler: Callable[..., Any]) -> Callable[[], None]:
    event = f"before-call.s3.{operation}"
    s3.client.meta.events.register(event, handler)
    return lambda: s3.client.meta.events.unregister(event, handler)


@pytest.fixture
def hooks() -> Iterator[list[Callable[[], None]]]:
    registered: list[Callable[[], None]] = []
    yield registered
    for undo in registered:
        undo()


def _record(s3: S3Inputs, operation: str, only: str = "") -> list[str]:
    urls: list[str] = []

    def note(params: dict[str, Any], **_: object) -> None:
        if only in params["url"]:
            urls.append(params["url"])

    _hook(s3, operation, note)
    return urls


class _Respond:
    """Answers the first calls to an operation with an error, then lets the real server answer."""

    def __init__(self, code: str, status: int, times: int, only: str = "") -> None:
        self.code, self.status, self.times, self.only = code, status, times, only
        self.calls = 0

    def __call__(self, params: dict[str, Any], **_: object) -> Any:
        if self.only not in params["url"] or self.calls >= self.times:
            return None
        self.calls += 1
        error = {"Error": {"Code": self.code, "Message": "injected"}}
        meta = {"ResponseMetadata": {"HTTPStatusCode": self.status}}
        return SimpleNamespace(status_code=self.status, headers={}), error | meta


class _Partial(_Respond):
    def __call__(self, params: dict[str, Any], **_: object) -> Any:
        if self.only not in params["url"] or self.calls >= self.times:
            return None
        self.calls += 1
        body = {"Errors": [{"Key": "uploads/x", "Code": self.code, "Message": "injected"}]}
        return SimpleNamespace(status_code=200, headers={}), body | {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }


def _swap_once(s3: S3Inputs, key_part: str, data: bytes) -> Callable[..., None]:
    other = s3_server.client_for(str(s3.client.meta.endpoint_url))
    done: list[str] = []

    def swap(params: dict[str, Any], **_: object) -> None:
        url: str = params["url"]
        if key_part in url and not done:
            done.append(url)
            other.put_object(Bucket=s3.bucket, Key=url.split(f"/{s3.bucket}/", 1)[1], Body=data)

    return swap


def _no_revision(s3: S3Inputs, content: str) -> None:
    assert not any(key.endswith("/bundle.json") for key in _keys(s3, "inputs/"))
    with pytest.raises(StoreError, match="no inputs"):
        s3.index(content)


def _swap_after_copy(
    s3: S3Inputs, key_part: str, data: bytes
) -> list[tuple[str, Callable[..., None]]]:
    """Replaces the copy of a file as S3 answers the copy, and drops the checksum from the answer."""
    other = s3_server.client_for(str(s3.client.meta.endpoint_url))

    def note(params: dict[str, Any], context: dict[str, Any], **_: object) -> None:
        context["target"] = params["url"].split(f"/{s3.bucket}/", 1)[1]

    def swap(parsed: dict[str, Any], context: dict[str, Any], **_: object) -> None:
        if key_part in context["target"]:
            other.put_object(Bucket=s3.bucket, Key=context["target"], Body=data)
            parsed["CopyObjectResult"].pop("ChecksumSHA256", None)

    return [("before-call.s3.CopyObject", note), ("after-call.s3.CopyObject", swap)]


def test_a_copy_replaced_after_it_was_made_is_refused_when_the_answer_has_no_checksum(
    s3: S3Inputs, bundle: Bundle
) -> None:
    upload_id = bundle.upload(s3)
    content = bundle.index().content_sha256
    for event, handler in _swap_after_copy(
        s3, f"inputs/{content}/files/brief.md", b"# Goal\n\nSomething else.\n"
    ):
        s3.client.meta.events.register(event, handler)
    with pytest.raises(UploadError, match=r"brief\.md changed while it was kept"):
        s3.finalize(upload_id)
    _no_revision(s3, content)
    assert _keys(s3, "uploads/") == []


def test_a_copy_is_proved_by_the_checksum_in_its_answer_with_no_read_back(
    s3: S3Inputs, bundle: Bundle
) -> None:
    upload_id = bundle.upload(s3)
    heads = _record(s3, "HeadObject")
    gets = _record(s3, "GetObject", f"/inputs/{bundle.index().content_sha256}/files/")
    s3.finalize(upload_id)
    assert (heads, gets) == ([], [])


def test_a_source_replaced_between_the_check_and_the_copy_is_refused(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = bundle.upload(s3)
    content = bundle.index().content_sha256
    other = s3_server.client_for(str(s3.client.meta.endpoint_url))
    swapped: list[str] = []

    def swap(params: dict[str, Any], **_: object) -> None:
        source = unquote(params["headers"]["x-amz-copy-source"]).split("/", 1)[1]
        if not swapped:
            swapped.append(source)
            other.put_object(Bucket=s3.bucket, Key=source, Body=b"swapped\n")

    hooks.append(_hook(s3, "CopyObject", swap))
    with pytest.raises(UploadError, match="changed while it was kept"):
        s3.finalize(upload_id)
    assert swapped[0].startswith(f"uploads/{upload_id}/files/")
    _no_revision(s3, content)


def test_throttling_is_retried(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    content = bundle.store_in(s3)
    throttle = _Respond("SlowDown", 503, times=2)
    hooks.append(_hook(s3, "GetObject", throttle))
    assert s3.index(content) == bundle.index()
    assert throttle.calls == 2


def test_persistent_throttling_surfaces_as_a_store_error(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    content = bundle.store_in(s3)
    hooks.append(_hook(s3, "GetObject", _Respond("SlowDown", 503, times=99)))
    with pytest.raises(StoreError, match="SlowDown"):
        s3.manifest(content)


def test_access_denied_on_a_copy_is_an_error_that_keeps_the_upload(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = bundle.upload(s3)
    hooks.append(_hook(s3, "CopyObject", _Respond("AccessDenied", 403, times=99)))
    with pytest.raises(StoreError, match="AccessDenied") as raised:
        s3.finalize(upload_id)
    assert not isinstance(raised.value, UploadError)
    assert len(_keys(s3, f"uploads/{upload_id}/")) == len(bundle.files) + 1
    _no_revision(s3, bundle.index().content_sha256)


def test_a_refused_upload_of_a_file_is_a_store_error(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = s3.open_upload(bundle.index())
    hooks.append(_hook(s3, "PutObject", _Respond("AccessDenied", 403, times=99, only="/files/")))
    with pytest.raises(StoreError, match="AccessDenied"):
        s3.put(upload_id, "brief.md", io.BytesIO(bundle.files["brief.md"]))


def test_credentials_the_server_rejects_are_a_store_error(
    s3: S3Inputs, s3_endpoint: str, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    client = s3_server.client_for(s3_endpoint, secret_key="wrong")
    denied = S3Inputs(s3.bucket, client, s3.cache)
    with pytest.raises(StoreError, match="S3 refused the request"):
        denied.index(content)


def test_a_delete_that_reports_failures_is_an_error(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = bundle.upload(s3)
    hooks.append(_hook(s3, "DeleteObjects", _Partial("AccessDenied", 200, times=99)))
    with pytest.raises(StoreError, match="could not delete 1 objects"):
        s3.abandon(upload_id)


def test_a_failed_cleanup_does_not_undo_a_published_revision(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]], caplog: pytest.LogCaptureFixture
) -> None:
    upload_id = bundle.upload(s3)
    hooks.append(_hook(s3, "DeleteObjects", _Partial("AccessDenied", 200, times=99)))
    with caplog.at_level("WARNING", logger="relay_store.s3"):
        assert s3.finalize(upload_id) == bundle.index()
    assert "could not remove upload" in caplog.text
    assert s3.index(bundle.index().content_sha256) == bundle.index()


def test_a_failed_cleanup_does_not_hide_the_refusal(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = bundle.upload(s3, bundle.index(manifest_sha256="0" * 64))
    hooks.append(_hook(s3, "DeleteObjects", _Partial("AccessDenied", 200, times=99)))
    with pytest.raises(UploadError, match="does not have the manifest hash"):
        s3.finalize(upload_id)


def test_missing_and_refused_objects_under_a_published_revision_are_store_errors(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    for name in ("files/brief.md", "manifest.json"):
        s3.client.delete_object(Bucket=s3.bucket, Key=f"inputs/{content}/{name}")
    with pytest.raises(ObjectMissingError):
        s3.input_file(content, "brief.md")
    with pytest.raises(ObjectMissingError):
        s3.manifest(content)
    assert s3.input_file(content, "context.json").read_bytes() == bundle.files["context.json"]
    s3.client.delete_object(Bucket=s3.bucket, Key=f"inputs/{content}/bundle.json")
    with pytest.raises(StoreError, match="no inputs"):
        s3.index(content)


def test_a_different_manifest_already_kept_is_refused(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3)
    content = bundle.index().content_sha256
    s3.client.put_object(Bucket=s3.bucket, Key=f"inputs/{content}/manifest.json", Body=b"{}")
    with pytest.raises(StoreError, match="different manifest"):
        s3.finalize(upload_id)
    _no_revision(s3, content)


def test_finalize_checks_the_bytes_it_hashed(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3)
    reads = _record(s3, "GetObject", only=f"/uploads/{upload_id}/files/run.yaml")
    s3.finalize(upload_id)
    assert len(reads) == 1


def test_a_link_in_the_cache_is_refused(s3: S3Inputs, bundle: Bundle, tmp_path: Path) -> None:
    content = bundle.store_in(s3)
    outside = tmp_path / "outside"
    outside.mkdir()
    (s3.cache / content).mkdir(parents=True)
    (s3.cache / content / "files").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StoreError, match="something other than a directory"):
        s3.input_file(content, "brief.md")
    assert list(outside.iterdir()) == []

    (s3.cache / content / "files").unlink()
    (s3.cache / content / "files").mkdir()
    (outside / "brief.md").write_bytes(bundle.files["brief.md"])
    (s3.cache / content / "files" / "brief.md").symlink_to(outside / "brief.md")
    with pytest.raises(StoreError, match="something other than a file"):
        s3.input_file(content, "brief.md")


def test_a_cache_hit_restores_the_read_only_mode(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    cached = s3.input_file(content, "brief.md")
    cached.chmod(0o644)
    assert s3.input_file(content, "brief.md").stat().st_mode & 0o222 == 0


def test_two_threads_fetching_one_uncached_file_both_get_it(s3: S3Inputs, bundle: Bundle) -> None:
    big = os.urandom(9 << 20)
    bundle.files["attachments/big.bin"] = big
    content = bundle.store_in(s3)
    start = threading.Barrier(2)

    def fetch(_: int) -> bytes:
        start.wait()
        return s3.input_file(content, "attachments/big.bin").read_bytes()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(fetch, range(2)))
    assert results == [big, big]
    assert [p.name for p in (s3.cache / content / "files" / "attachments").iterdir()] == ["big.bin"]


def test_a_damaged_published_revision_is_repaired_by_finalizing_it_again(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    _overwrite(s3, f"inputs/{content}/files/brief.md", b"# Goal\n\nSomething else.\n")
    s3.client.delete_object(Bucket=s3.bucket, Key=f"inputs/{content}/files/context.json")
    _overwrite(s3, f"inputs/{content}/manifest.json", b"{}")
    with pytest.raises(StoreError):
        s3.input_file(content, "brief.md")
    assert bundle.store_in(s3) == content
    for path, data in bundle.files.items():
        assert s3.input_file(content, path).read_bytes() == data
    assert manifest_hash(s3.manifest(content)) == bundle.index().manifest_sha256
    assert _keys(s3) == _expected_keys(bundle)


def test_an_intact_revision_is_not_copied_again(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    bundle.store_in(s3)
    copies = _record(s3, "CopyObject")
    bundle.store_in(s3)
    assert copies == []


def test_the_deadline_bounds_an_operation(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    content = bundle.store_in(s3)
    hooks.append(_hook(s3, "GetObject", _Respond("SlowDown", 503, times=99)))
    started = time.monotonic()
    with pytest.raises(StoreError, match=r"deadline of 0.5 seconds passed"):
        S3Inputs(s3.bucket, s3.client, s3.cache, deadline=0.5).index(content)
    assert time.monotonic() - started < 3


def test_a_closed_port_is_a_store_error(s3: S3Inputs) -> None:
    client = s3_server.client_for("http://127.0.0.1:1")
    with pytest.raises(StoreError, match="S3 could not be read"):
        S3Inputs(s3.bucket, client, s3.cache).index("0" * 64)


def test_a_server_that_never_answers_is_a_store_error(s3: S3Inputs) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        client = s3_server.client_for(
            f"http://127.0.0.1:{listener.getsockname()[1]}", read_timeout=1
        )
        started = time.monotonic()
        with pytest.raises(StoreError, match="S3 could not be read"):
            S3Inputs(s3.bucket, client, s3.cache).index("0" * 64)
    assert time.monotonic() - started < 30


def test_a_conditional_put_whose_reply_was_lost_is_a_success(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = bundle.upload(s3)
    lost: list[str] = []

    def lose_reply(http_response: Any, parsed: dict[str, Any], **_: object) -> None:
        url: str = http_response.url
        if "/inputs/" in url and url.endswith("/bundle.json") and not lost:
            lost.append(url)
            http_response.status_code = 503
            parsed["Error"] = {"Code": "ServiceUnavailable", "Message": "reply lost"}

    s3.client.meta.events.register("after-call.s3.PutObject", lose_reply)
    try:
        assert s3.finalize(upload_id) == bundle.index()
    finally:
        s3.client.meta.events.unregister("after-call.s3.PutObject", lose_reply)
    assert len(lost) == 1
    assert s3.index(bundle.index().content_sha256) == bundle.index()


def test_an_upload_is_swept_by_its_index_and_never_by_its_files(
    s3: S3Inputs, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = bundle.store_in(s3)
    no_index = uuid4().hex
    s3.client.put_object(Bucket=s3.bucket, Key=f"uploads/{no_index}/files/a", Body=b"a")
    old_index = s3.open_upload(bundle.index())
    time.sleep(2)
    boundary = time.time()
    s3.put(old_index, "brief.md", io.BytesIO(bundle.files["brief.md"]))
    fresh_no_index = uuid4().hex
    s3.client.put_object(Bucket=s3.bucket, Key=f"uploads/{fresh_no_index}/files/a", Body=b"a")
    _sweep_clock_between(monkeypatch, boundary)
    bundle.upload(s3)
    assert _keys(s3, f"uploads/{no_index}/") == []
    assert _keys(s3, f"uploads/{old_index}/") == []
    assert _keys(s3, f"uploads/{fresh_no_index}/")
    assert s3.index(content) == bundle.index()


def _entry(bundle: Bundle, path: str) -> Any:
    return next(item for item in bundle.index().files if item.path == path)


def test_a_whole_object_checksum_is_compared_without_reading_the_object(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    key = f"inputs/{content}/files/brief.md"
    head = s3.client.head_object(Bucket=s3.bucket, Key=key, ChecksumMode="ENABLED")
    assert head["ChecksumSHA256"]
    reads = _record(s3, "GetObject")
    assert s3._objects.intact(key, _entry(bundle, "brief.md"))
    assert reads == []


def test_an_object_without_a_sha256_is_read_back(s3: S3Inputs, bundle: Bundle) -> None:
    content = bundle.store_in(s3)
    key = f"inputs/{content}/files/brief.md"
    s3.client.put_object(
        Bucket=s3.bucket, Key=key, Body=bundle.files["brief.md"], ChecksumAlgorithm="CRC32"
    )
    assert "ChecksumSHA256" not in s3.client.head_object(
        Bucket=s3.bucket, Key=key, ChecksumMode="ENABLED"
    )
    reads = _record(s3, "GetObject")
    assert s3._objects.intact(key, _entry(bundle, "brief.md"))
    assert len(reads) == 1
    s3.client.put_object(Bucket=s3.bucket, Key=key, Body=b"x", ChecksumAlgorithm="CRC32")
    assert not s3._objects.intact(key, _entry(bundle, "brief.md"))


def test_the_codes_the_real_server_returns_map_to_store_errors(s3: S3Inputs) -> None:
    with pytest.raises(ObjectMissingError):
        s3._objects.call(partial(s3.client.head_object, Bucket=s3.bucket, Key="inputs/none"))
    with pytest.raises(ObjectMissingError):
        s3._objects.call(partial(s3.client.get_object, Bucket=s3.bucket, Key="inputs/none"))
    s3.client.put_object(Bucket=s3.bucket, Key="inputs/once", Body=b"a")
    with pytest.raises(PreconditionError):
        s3._objects.call(
            partial(
                s3.client.put_object,
                Bucket=s3.bucket,
                Key="inputs/once",
                Body=b"b",
                IfNoneMatch="*",
            )
        )
    s3._objects.delete(["inputs/none", "inputs/once"])
    with pytest.raises(StoreError, match="NoSuchBucket"):
        S3Inputs("relay-no-such-bucket", s3.client, s3.cache)._objects.delete(["a"])


def test_a_throttled_read_that_never_clears_is_unavailable(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    content = bundle.store_in(s3)
    hooks.append(_hook(s3, "GetObject", _Respond("SlowDown", 503, times=99)))
    with pytest.raises(StoreUnavailableError):
        s3.index(content)


def test_a_refusal_that_retrying_cannot_fix_is_not_unavailable(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    content = bundle.store_in(s3)
    hooks.append(_hook(s3, "GetObject", _Respond("AccessDenied", 403, times=99)))
    with pytest.raises(StoreError) as caught:
        s3.index(content)
    assert not isinstance(caught.value, StoreUnavailableError)


def test_a_write_that_keeps_conflicting_is_unavailable(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    upload_id = bundle.upload(s3)
    hooks.append(
        _hook(
            s3, "PutObject", _Respond("ConditionalRequestConflict", 409, times=99, only="manifest")
        )
    )
    with pytest.raises(StoreUnavailableError, match="contended"):
        s3.finalize(upload_id)


@pytest.mark.parametrize("round_", range(5))
def test_one_worker_failing_during_the_keep_gives_the_same_422_every_time(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]], round_: int
) -> None:
    upload_id = bundle.upload(s3)
    hooks.append(
        _hook(
            s3, "CopyObject", _Respond("PreconditionFailed", 412, times=1, only="/files/run.yaml")
        )
    )
    with pytest.raises(UploadError) as caught:
        s3.finalize(upload_id)
    assert caught.value.problems == ["run.yaml changed while it was kept"]
    assert _keys(s3, "uploads/") == []


def test_an_object_that_vanishes_between_the_check_and_the_read_is_an_upload_problem(
    s3: S3Inputs, bundle: Bundle, hooks: list[Callable[[], None]]
) -> None:
    bundle.files["acceptance.json"] += b"\n" * (1 << 20)
    upload_id = bundle.upload(s3)
    calls: list[str] = []

    def vanish(params: dict[str, Any], **_: object) -> Any:
        if "/files/acceptance.json" not in params["url"]:
            return None
        calls.append(params["url"])
        if len(calls) < 2:
            return None
        error = {"Error": {"Code": "NoSuchKey", "Message": "gone"}}
        meta = {"ResponseMetadata": {"HTTPStatusCode": 404}}
        return SimpleNamespace(status_code=404, headers={}), error | meta

    hooks.append(_hook(s3, "GetObject", vanish))
    with pytest.raises(UploadError) as caught:
        s3.finalize(upload_id)
    assert caught.value.problems == ["acceptance.json was not uploaded"]

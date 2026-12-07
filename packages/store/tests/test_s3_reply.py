"""What finalize holds in memory, and what it does when the checksum in a copy's answer is wrong."""

import base64
import hashlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

import s3_server
from bundle_fixture import Bundle
from relay_domain.bundle import BRIEF_FILE, RUN_FILE
from relay_store.errors import UploadError
from relay_store.s3 import S3Inputs
from relay_store.s3_checks import _Held, file_problems

pytestmark = pytest.mark.docker

MIB = 1 << 20


def b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def put_all(s3: S3Inputs, upload_id: str, files: dict[str, bytes]) -> None:
    def put(item: tuple[str, bytes]) -> None:
        path, data = item
        s3.client.put_object(
            Bucket=s3.bucket,
            Key=f"uploads/{upload_id}/files/{path}",
            Body=data,
            ChecksumSHA256=b64(data),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(put, files.items()))


def test_only_the_files_the_checks_and_the_submit_read_are_held(s3: S3Inputs) -> None:
    bundle = Bundle()
    for number in range(40):
        bundle.files[f"top{number:02d}.bin"] = bytes([number]) * MIB
    upload_id = s3.open_upload(bundle.index())
    put_all(s3, upload_id, bundle.files)
    problems, _, captured = file_problems(
        s3._objects, bundle.index(), f"uploads/{upload_id}/files/"
    )
    assert problems == []
    assert set(captured) == {
        "run.yaml",
        "acceptance.json",
        "brief.md",
        "context.json",
        "decisions.jsonl",
        "source.json",
    }
    assert captured["brief.md"] == bundle.files["brief.md"]


def test_a_file_over_the_limit_is_not_held(s3: S3Inputs) -> None:
    bundle = Bundle()
    bundle.files[BRIEF_FILE] = b"x" * (MIB + 1)
    upload_id = s3.open_upload(bundle.index())
    put_all(s3, upload_id, bundle.files)
    _, _, captured = file_problems(s3._objects, bundle.index(), f"uploads/{upload_id}/files/")
    assert BRIEF_FILE not in captured


def test_a_stored_object_larger_than_declared_is_refused_and_only_the_declared_size_is_held(
    s3: S3Inputs,
) -> None:
    bundle = Bundle()
    upload_id = s3.open_upload(bundle.index())
    put_all(s3, upload_id, bundle.files)
    big = bundle.files[RUN_FILE] + b"#" * (8 * MIB)
    key = f"uploads/{upload_id}/files/{RUN_FILE}"
    s3.client.put_object(Bucket=s3.bucket, Key=key, Body=big, ChecksumSHA256=b64(big))
    problems, _, captured = file_problems(
        s3._objects, bundle.index(), f"uploads/{upload_id}/files/"
    )
    assert problems == ["run.yaml does not match the bundle index"]
    assert RUN_FILE not in captured
    sink = _Held(len(bundle.files[RUN_FILE]))
    size, sha256, _ = s3._objects.measure(key, sink)
    assert (size, sha256) == (len(big), hashlib.sha256(big).hexdigest())
    assert sink.getvalue() == big[: len(bundle.files[RUN_FILE])]


def reply_rewriter(s3: S3Inputs, rewrite: Callable[[str], str], swap: bytes | None) -> list[str]:
    """Rewrites the checksum in the answer to each copy of brief.md, and replaces the copy first
    when `swap` is given. Returns the keys it touched."""
    other = s3_server.client_for(str(s3.client.meta.endpoint_url))
    touched: list[str] = []

    def note(params: dict[str, Any], context: dict[str, Any], **_: object) -> None:
        context["target"] = params["url"].split(f"/{s3.bucket}/", 1)[1]

    def change(parsed: dict[str, Any], context: dict[str, Any], **_: object) -> None:
        if not context["target"].endswith("/files/brief.md"):
            return
        touched.append(context["target"])
        if swap is not None:
            other.put_object(Bucket=s3.bucket, Key=context["target"], Body=swap)
        result = parsed["CopyObjectResult"]
        result["ChecksumSHA256"] = rewrite(result.get("ChecksumSHA256", ""))

    s3.client.meta.events.register("before-call.s3.CopyObject", note)
    s3.client.meta.events.register("after-call.s3.CopyObject", change)
    return touched


def heads(s3: S3Inputs) -> list[str]:
    seen: list[str] = []
    s3.client.meta.events.register(
        "before-call.s3.HeadObject", lambda params, **_: seen.append(params["url"])
    )
    return seen


REWRITES = [lambda _: b64(b"other"), lambda right: right + "-2"]


@pytest.mark.parametrize("rewrite", REWRITES, ids=["wrong", "composite"])
def test_a_wrong_checksum_in_the_answer_sends_the_copy_to_the_fallback_check(
    s3: S3Inputs, rewrite: Callable[[str], str]
) -> None:
    upload_id = Bundle().upload(s3)
    touched = reply_rewriter(s3, rewrite, None)
    seen = heads(s3)
    s3.finalize(upload_id)
    assert len(touched) == 1
    assert any(url.endswith("/files/brief.md") for url in seen)


@pytest.mark.parametrize("rewrite", REWRITES, ids=["wrong", "composite"])
def test_a_swapped_copy_behind_a_wrong_checksum_is_refused_and_nothing_is_kept(
    s3: S3Inputs, rewrite: Callable[[str], str]
) -> None:
    upload_id = Bundle().upload(s3)
    reply_rewriter(s3, rewrite, b"# Goal\n\nSomething else.\n")
    with pytest.raises(UploadError, match=r"brief\.md changed while it was kept"):
        s3.finalize(upload_id)
    pages = s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket, Prefix="inputs/")
    assert not any(
        item["Key"].endswith("/bundle.json") for page in pages for item in page.get("Contents", [])
    )


def test_a_source_stored_without_our_checksum_is_kept_with_the_one_s3_computes(
    s3: S3Inputs,
) -> None:
    bundle = Bundle()
    upload_id = s3.open_upload(bundle.index())
    for path, data in bundle.files.items():
        s3.client.put_object(Bucket=s3.bucket, Key=f"uploads/{upload_id}/files/{path}", Body=data)
    content = s3.finalize(upload_id).content_sha256
    head = s3.client.head_object(
        Bucket=s3.bucket, Key=f"inputs/{content}/files/brief.md", ChecksumMode="ENABLED"
    )
    assert head["ChecksumSHA256"] == b64(bundle.files["brief.md"])

"""Finalizing a bundle of 160 files: what is refused, what is kept, and what is counted."""

import base64
import hashlib
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from bundle_fixture import Bundle
from relay_store.calls import counting, watch
from relay_store.errors import UploadError
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

FILES = 160
VICTIM = "attachments/f0080.dat"
OTHER = "attachments/f0081.dat"


def many() -> Bundle:
    bundle = Bundle()
    number = 0
    while len(bundle.files) < FILES:
        bundle.files[f"attachments/f{number:04d}.dat"] = (
            hashlib.sha256(str(number).encode()).digest() * 64
        )
        number += 1
    return bundle


def keys(s3: S3Inputs, prefix: str) -> list[str]:
    pages = s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket, Prefix=prefix)
    return [item["Key"] for page in pages for item in page.get("Contents", [])]


def put(s3: S3Inputs, upload_id: str, path: str, data: bytes) -> None:
    s3.client.put_object(
        Bucket=s3.bucket,
        Key=f"uploads/{upload_id}/files/{path}",
        Body=data,
        ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
    )


def upload(s3: S3Inputs, bundle: Bundle) -> str:
    upload_id = s3.open_upload(bundle.index())
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda item: put(s3, upload_id, *item), bundle.files.items()))
    return upload_id


def tamper(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    data = bundle.files[VICTIM]
    put(s3, upload_id, VICTIM, bytes([data[0] ^ 1]) + data[1:])


def truncate(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    put(s3, upload_id, VICTIM, bundle.files[VICTIM][:-1])


def oversize(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    put(s3, upload_id, VICTIM, bundle.files[VICTIM] + b"x")


def remove(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    s3.client.delete_object(Bucket=s3.bucket, Key=f"uploads/{upload_id}/files/{VICTIM}")


def swap(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    put(s3, upload_id, VICTIM, bundle.files[OTHER])
    put(s3, upload_id, OTHER, bundle.files[VICTIM])


def stray(s3: S3Inputs, bundle: Bundle, upload_id: str) -> None:
    put(s3, upload_id, "attachments/not-declared.dat", b"x")


@pytest.mark.parametrize(
    "damage", [tamper, truncate, oversize, remove, swap, stray], ids=lambda f: f.__name__
)
def test_one_bad_file_among_many_refuses_the_upload_and_keeps_nothing(
    s3: S3Inputs, damage: Callable[[S3Inputs, Bundle, str], None]
) -> None:
    bundle = many()
    assert len(bundle.files[VICTIM]) == len(bundle.files[OTHER])
    upload_id = upload(s3, bundle)
    damage(s3, bundle, upload_id)
    with pytest.raises(UploadError):
        s3.finalize(upload_id, keep=True)
    assert keys(s3, "inputs/") == []
    assert keys(s3, "uploads/") == []


def test_every_file_of_a_bundle_is_kept_and_verified_against_the_index(s3: S3Inputs) -> None:
    bundle = many()
    kept = s3.accept(upload(s3, bundle))
    assert kept.index == bundle.index()
    assert kept.manifest == s3.manifest(kept.index.content_sha256)
    assert kept.brief == bundle.files["brief.md"]
    for path, data in bundle.files.items():
        assert s3.input_file(kept.index.content_sha256, path).read_bytes() == data


class Requests:
    """Every request the client sends, from whichever thread sends it."""

    def __init__(self, s3: S3Inputs) -> None:
        self.keys: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        s3.client.meta.events.register("before-call.s3.*", self._note)

    def _note(self, model: Any, params: dict[str, Any], **_: object) -> None:
        with self._lock:
            self.keys.append((model.name, params["url"]))

    def count(self, operation: str, part: str = "") -> int:
        return sum(1 for name, url in self.keys if name == operation and part in url)


def test_the_calls_counted_are_the_calls_made_on_every_thread(s3: S3Inputs) -> None:
    watch(s3.client, "s3")
    bundle = many()
    upload_id = upload(s3, bundle)
    requests = Requests(s3)
    with counting() as calls:
        s3.finalize(upload_id)
    assert calls.count["s3"] == len(requests.keys)
    assert requests.count("GetObject", "/files/") >= FILES
    assert requests.count("CopyObject") == FILES
    assert calls.count["s3"] > 2 * FILES


def test_a_finalize_reads_each_file_once_and_the_index_once(s3: S3Inputs) -> None:
    bundle = many()
    upload_id = upload(s3, bundle)
    requests = Requests(s3)
    s3.finalize(upload_id, keep=True)
    for path in bundle.files:
        assert requests.count("GetObject", f"/uploads/{upload_id}/files/{path}") == 1, path
    assert requests.count("GetObject", f"/uploads/{upload_id}/bundle.json") == 1
    assert requests.count("HeadObject") == 0

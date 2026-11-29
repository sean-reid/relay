import base64
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from idp_fixture import FakeIdp

import relay_api.uploads as uploads
from api_server import call, queue
from bundle_fixture import Bundle
from relay_api.uploads import (
    MAX_FILES,
    MAX_PATH_CHARS,
    MAX_RESPONSE_BYTES,
    file_entry,
)
from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_store.backend import Backend
from relay_store.clients import s3_client
from relay_store.presign import presign_put
from relay_store.s3 import S3Inputs

FINALIZE_SECONDS = 15
SESSION_TOKEN_CHARS = 2000
WORST_PATH = "=" * 99 + "/" + "=" * 99 + "/" + "=" * 100


def capped_bundle(count: int = MAX_FILES) -> Bundle:
    bundle = Bundle()
    for number in range(count - len(bundle.files)):
        bundle.files[f"attachments/f{number:04d}.txt"] = f"file {number}\n".encode()
    return bundle


def test_the_cap_fits_a_response_signed_with_a_session_token_and_the_longest_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ASIAEXAMPLEEXAMPLE12")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s" * 40)
    monkeypatch.setenv("AWS_SESSION_TOKEN", "t" * SESSION_TOKEN_CHARS)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    assert len(WORST_PATH) == MAX_PATH_CHARS
    entry = BundleFile(path=WORST_PATH, sha256="f" * 64, size=1)
    bucket = "b" * 63
    key = f"uploads/{'0' * 32}/files/{WORST_PATH}"
    signed = presign_put(s3_client(), bucket, key, entry, 900)
    held = file_entry(WORST_PATH, signed)
    assert "X-Amz-Security-Token" in signed.url
    per_entry = len(json.dumps([held])) - 2
    total = per_entry * MAX_FILES
    assert total < MAX_RESPONSE_BYTES * 0.8, f"{per_entry} bytes per entry, {total} in all"


def test_a_response_over_the_size_bound_is_refused_not_sent(
    api: str, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploads, "MAX_RESPONSE_BYTES", 1000)
    index = capped_bundle(40).index().model_dump(mode="json")
    response = call(api, idp, "POST", "/uploads", json={"index": index})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "too_large"


@pytest.mark.docker
def test_a_bundle_at_the_cap_gets_its_urls_quickly(api: str, idp: FakeIdp) -> None:
    index = capped_bundle().index().model_dump(mode="json")
    assert len(index["files"]) == MAX_FILES
    started = time.monotonic()
    response = call(api, idp, "POST", "/uploads", json={"index": index})
    assert response.status_code == 201, response.text
    assert time.monotonic() - started < 5
    assert len(response.content) < MAX_RESPONSE_BYTES


@pytest.mark.docker
def test_finalize_at_the_cap_finishes_inside_the_bound(cloud: Backend) -> None:
    assert isinstance(cloud.inputs, S3Inputs)
    inputs = cloud.inputs
    bundle = capped_bundle()
    upload_id = inputs.open_upload(bundle.index())

    def put(item: tuple[str, bytes]) -> None:
        path, data = item
        inputs.client.put_object(
            Bucket=inputs.bucket,
            Key=f"uploads/{upload_id}/files/{path}",
            Body=data,
            ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(put, bundle.files.items()))
    started = time.monotonic()
    index = inputs.finalize(upload_id)
    elapsed = time.monotonic() - started
    assert index == bundle.index()
    print(f"finalize of {MAX_FILES} files took {elapsed:.2f} s of {FINALIZE_SECONDS} s")
    assert elapsed < FINALIZE_SECONDS, f"{elapsed:.1f} s for {MAX_FILES} files"


@pytest.mark.docker
def test_one_file_past_the_cap_is_refused(api: str, idp: FakeIdp) -> None:
    index = capped_bundle(MAX_FILES + 1).index().model_dump(mode="json")
    response = call(api, idp, "POST", "/uploads", json={"index": index})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "too_large"
    queued = queue(api, idp, "k", content_sha256="0" * 64)
    assert queued.status_code == 404


@pytest.mark.docker
def test_a_path_past_the_limit_is_refused(api: str, idp: FakeIdp) -> None:
    bundle = capped_bundle(10)
    long = "a" * (MAX_PATH_CHARS + 1)
    entry = BundleFile(path=long, sha256="1" * 64, size=1)
    files = tuple(sorted((*bundle.index().files, entry), key=lambda item: item.path))
    index = BundleIndex(
        schema_version="1.0",
        manifest_sha256=bundle.index().manifest_sha256,
        content_sha256=content_hash(files),
        files=files,
    )
    response = call(api, idp, "POST", "/uploads", json={"index": index.model_dump(mode="json")})
    assert response.status_code == 413
    assert str(MAX_PATH_CHARS) in response.json()["error"]["message"]

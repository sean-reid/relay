import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from bundle_fixture import Bundle
from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_store.errors import TooLargeError, UnknownUploadError, UploadError
from relay_store.presign import CHECKSUM_HEADER, MAX_PUT_BYTES
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

PATH = "brief.md"


def _put(url: str, body: bytes, headers: dict[str, str]) -> httpx2.Response:
    return httpx2.put(url, content=body, headers=headers, timeout=10)


def _opened(s3: S3Inputs, bundle: Bundle) -> str:
    return s3.open_upload(bundle.index())


def test_a_presigned_put_stores_exactly_the_declared_file(s3: S3Inputs, bundle: Bundle) -> None:
    upload_id = _opened(s3, bundle)
    for path, data in bundle.files.items():
        signed = s3.presign_put(upload_id, path, 900)
        assert _put(signed.url, data, signed.headers).status_code == 200
    assert s3.finalize(upload_id) == bundle.index()


def test_the_url_signs_the_length_and_checksum_as_headers(s3: S3Inputs, bundle: Bundle) -> None:
    signed = s3.presign_put(_opened(s3, bundle), PATH, 900)
    query = parse_qs(urlsplit(signed.url).query)
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-Expires"] == ["900"]
    assert set(query["X-Amz-SignedHeaders"][0].split(";")) >= {"content-length", CHECKSUM_HEADER}
    digest = hashlib.sha256(bundle.files[PATH]).digest()
    assert signed.headers == {CHECKSUM_HEADER: base64.b64encode(digest).decode()}
    assert signed.expires_at.tzinfo is not None


def test_s3_refuses_other_bytes_of_the_declared_length(s3: S3Inputs, bundle: Bundle) -> None:
    signed = s3.presign_put(_opened(s3, bundle), PATH, 900)
    wrong = bytes(len(bundle.files[PATH]))
    response = _put(signed.url, wrong, signed.headers)
    assert response.status_code == 400
    assert "BadDigest" in response.text


@pytest.mark.parametrize(
    "change",
    ["length", "checksum", "missing checksum", "key"],
)
def test_the_signature_refuses_a_request_that_differs_from_the_declaration(
    s3: S3Inputs, bundle: Bundle, change: str
) -> None:
    signed = s3.presign_put(_opened(s3, bundle), PATH, 900)
    body, headers, url = bundle.files[PATH], dict(signed.headers), signed.url
    if change == "length":
        body += b"x"
    elif change == "checksum":
        other = hashlib.sha256(b"other").digest()
        headers[CHECKSUM_HEADER] = base64.b64encode(other).decode()
    elif change == "missing checksum":
        headers = {}
    else:
        url = url.replace(PATH, "run.yaml")
    response = _put(url, body, headers)
    assert response.status_code == 403
    assert "SignatureDoesNotMatch" in response.text


def test_an_expired_url_is_refused(s3: S3Inputs, bundle: Bundle) -> None:
    signed = s3.presign_put(_opened(s3, bundle), PATH, 1)
    deadline = signed.expires_at.timestamp() + 2
    time.sleep(max(0.0, deadline - time.time()))
    assert _put(signed.url, bundle.files[PATH], signed.headers).status_code == 403


def test_finalize_rejects_an_object_that_does_not_match_the_index(
    s3: S3Inputs, bundle: Bundle
) -> None:
    upload_id = _opened(s3, bundle)
    for path, data in bundle.files.items():
        signed = s3.presign_put(upload_id, path, 900)
        assert _put(signed.url, data, signed.headers).status_code == 200
    key = f"uploads/{upload_id}/files/{PATH}"
    s3.client.put_object(Bucket=s3.bucket, Key=key, Body=b"replaced after upload\n")
    with pytest.raises(UploadError) as caught:
        s3.finalize(upload_id)
    assert caught.value.problems == [f"{PATH} does not match the bundle index"]


def test_a_path_outside_the_index_is_not_signed(s3: S3Inputs, bundle: Bundle) -> None:
    with pytest.raises(UploadError, match="not in the bundle index"):
        s3.presign_put(_opened(s3, bundle), "elsewhere.txt", 900)


def test_an_unknown_upload_is_not_signed(s3: S3Inputs) -> None:
    with pytest.raises(UnknownUploadError):
        s3.presign_put("0" * 32, PATH, 900)


def test_a_file_over_five_gibibytes_is_not_signed(s3: S3Inputs, bundle: Bundle) -> None:
    index = bundle.index()
    big = BundleFile(path=PATH, sha256=index.files[0].sha256, size=MAX_PUT_BYTES + 1)
    declared = BundleIndex(
        schema_version="1.0",
        manifest_sha256=index.manifest_sha256,
        content_sha256=content_hash((big,)),
        files=(big,),
    )
    upload_id = s3.open_upload(declared)
    with pytest.raises(TooLargeError):
        s3.presign_put(upload_id, PATH, 900)

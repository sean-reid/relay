"""Keys, checksums, and cache paths for S3 inputs, and the uploads that were left behind."""

import base64
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.manifest import RunManifest
from relay_store.errors import StoreError, UnknownInputsError
from relay_store.local import CONTENT_HASH, FILES_DIR, UPLOAD_ID
from relay_store.s3_errors import translate

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

PART = 8 << 20
SWEEP_INTERVAL = 60 * 60
DELETE_BATCH = 1000


@dataclass(frozen=True)
class Kept:
    """Verified inputs: their index and manifest, and the brief's bytes when they were read to
    verify it and it is at most 1 MiB."""

    index: BundleIndex
    manifest: RunManifest
    brief: bytes | None = None


def upload_prefix(upload_id: str) -> str:
    return f"uploads/{upload_id}/"


def list_objects(client: "S3Client", bucket: str, prefix: str) -> list[Any]:
    """Every object under the prefix. A failure is a StoreError."""
    try:
        pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        return [item for page in pages for item in page.get("Contents", [])]
    except Exception as error:
        translated = translate(error)
        if translated is None:
            raise
        raise translated from error


def stale_keys(items: list[Any], cutoff: datetime) -> list[str]:
    """The keys of uploads whose index is older than the cutoff, and of uploads with no index
    whose oldest object is."""
    uploads: dict[str, list[Any]] = {}
    for item in items:
        upload_id = item["Key"].split("/", 2)[1]
        if UPLOAD_ID.fullmatch(upload_id):
            uploads.setdefault(upload_id, []).append(item)
    stale: list[str] = []
    for upload_id, held in uploads.items():
        marker = upload_prefix(upload_id) + INDEX_FILE
        index = next((item for item in held if item["Key"] == marker), None)
        stamp = (index or min(held, key=lambda item: item["LastModified"]))["LastModified"]
        if stamp < cutoff:
            stale += [item["Key"] for item in held]
    return stale


def cache_path(cache: Path, content_sha256: str, path: str) -> Path:
    """The cached location of a file, with every directory above it made and none a link."""
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = cache / content_sha256 / FILES_DIR / path
    current = cache
    for part in target.relative_to(cache).parts[:-1]:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            current.mkdir(exist_ok=True)
            mode = current.lstat().st_mode
        if not stat.S_ISDIR(mode):
            raise StoreError(f"the cache holds something other than a directory at {current}")
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return target
    if not stat.S_ISREG(mode):
        raise StoreError(f"the cache holds something other than a file at {target}")
    return target


def checksum_args(size: int, digest: bytes) -> dict[str, str]:
    if size < PART:
        return {"ChecksumSHA256": b64(digest)}
    return {"ChecksumAlgorithm": "SHA256"}


def b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode()


def inputs_prefix(content_sha256: str) -> str:
    return f"inputs/{content_sha256}/"


def require_hash(content_sha256: str) -> None:
    if not CONTENT_HASH.fullmatch(content_sha256):
        raise UnknownInputsError(f"no inputs {content_sha256}")


def require_same(kept: bytes, index: BundleIndex) -> None:
    if parse_index(kept) != index:
        raise StoreError(f"different inputs are already kept under {index.content_sha256}")


def parse_index(data: bytes) -> BundleIndex:
    try:
        return BundleIndex.model_validate_json(data)
    except ValueError as error:
        raise StoreError("a stored bundle index is damaged") from error

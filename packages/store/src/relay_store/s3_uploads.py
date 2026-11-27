"""Listing and clearing objects, and finding the uploads that were left behind."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from relay_domain.bundle import INDEX_FILE
from relay_store.local import UPLOAD_ID
from relay_store.s3_errors import translate

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SWEEP_INTERVAL = 60 * 60
DELETE_BATCH = 1000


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

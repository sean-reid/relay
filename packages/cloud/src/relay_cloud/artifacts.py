"""The API package in the state bucket, which the function is created from."""

import hashlib
import time
from pathlib import Path
from typing import Any

from boto3.exceptions import Boto3Error
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

PART_BYTES = 8 * 1024 * 1024
VERSION_ATTEMPTS = 6
VERSION_PAUSE_SECONDS = 5.0
TRANSFER = TransferConfig(
    multipart_threshold=PART_BYTES, multipart_chunksize=PART_BYTES, max_concurrency=2
)


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()[:12]


def _version(s3: Any, bucket: str, key: str, account: str) -> str | None:
    """The object's version id, or None when it is missing or has no real version yet."""
    try:
        found = str(
            s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account).get("VersionId")
            or ""
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return found if found and found != "null" else None


def _reason(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    return type(error).__name__


def upload(
    s3: Any,
    bucket: str,
    package: Path,
    account: str,
    *,
    attempts: int = VERSION_ATTEMPTS,
    pause: float = VERSION_PAUSE_SECONDS,
    name: str = "relay-api",
) -> tuple[str, str]:
    """The key and version id of the package, named `name`, uploaded in parts unless it is already there.

    A bucket that has only just become versioned can store an upload with no version id for a
    while, so an upload that comes back without a real one is made again, up to `attempts` times.
    """
    key = f"artifacts/{name}-{_digest(package)}.zip"
    try:
        for attempt in range(attempts):
            version = _version(s3, bucket, key, account)
            if version:
                return key, version
            s3.upload_file(
                str(package),
                bucket,
                key,
                Config=TRANSFER,
                ExtraArgs={"ExpectedBucketOwner": account},
            )
            version = _version(s3, bucket, key, account)
            if version:
                return key, version
            if attempt < attempts - 1:
                time.sleep(pause)
    except (ClientError, BotoCoreError, Boto3Error, OSError) as error:
        raise CloudError(
            f"I couldn't upload the API package to {bucket} ({_reason(error)}). "
            "Run me again; an upload that stopped halfway is started over."
        ) from None
    raise CloudError(
        f"{bucket} gave the package no version id after {attempts} tries, so it may not be "
        "versioned yet. Run me again in a minute."
    )

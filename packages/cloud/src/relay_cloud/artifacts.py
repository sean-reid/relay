"""The API package in the state bucket, which the function is created from."""

import hashlib
from pathlib import Path
from typing import Any

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

PART_BYTES = 8 * 1024 * 1024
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
    try:
        return str(
            s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account).get("VersionId")
            or ""
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _reason(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    return type(error).__name__


def upload(s3: Any, bucket: str, package: Path, account: str) -> tuple[str, str]:
    """The key and version id of the package, uploaded in parts unless it is already there."""
    key = f"artifacts/relay-api-{_digest(package)}.zip"
    try:
        version = _version(s3, bucket, key, account)
        if version is None:
            s3.upload_file(
                str(package),
                bucket,
                key,
                Config=TRANSFER,
                ExtraArgs={"ExpectedBucketOwner": account},
            )
            version = _version(s3, bucket, key, account)
    except (ClientError, BotoCoreError, OSError) as error:
        raise CloudError(
            f"I couldn't upload the API package to {bucket} ({_reason(error)}). "
            "Run me again; an upload that stopped halfway is started over."
        ) from None
    if not version:
        raise CloudError(
            f"{bucket} gave the package no version id, so it is not versioned. Run me again."
        )
    return key, version

"""Presigned uploads: a URL that accepts one object, of one length, with one SHA-256."""

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from relay_domain.bundle import BundleFile
from relay_store.errors import TooLargeError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

MAX_PUT_BYTES = 5 << 30
CHECKSUM_HEADER = "x-amz-checksum-sha256"


@dataclass(frozen=True)
class Presigned:
    url: str
    headers: dict[str, str]
    expires_at: datetime


def presign_put(
    client: "S3Client", bucket: str, key: str, entry: BundleFile, expires_seconds: int
) -> Presigned:
    """Sign a PUT of `key` that binds the entry's length and checksum, both as signed headers.

    Raises TooLargeError for a file a single PUT cannot carry. The client must sign with
    signature version 4; version 2 leaves the length unbound.
    """
    if entry.size > MAX_PUT_BYTES:
        raise TooLargeError(f"{entry.path} is larger than a single upload can carry")
    checksum = base64.b64encode(bytes.fromhex(entry.sha256)).decode()
    expires_at = datetime.now(UTC) + timedelta(seconds=expires_seconds)
    url = client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": bucket,
            "Key": key,
            "ContentLength": entry.size,
            "ChecksumSHA256": checksum,
        },
        ExpiresIn=expires_seconds,
    )
    return Presigned(url, {CHECKSUM_HEADER: checksum}, expires_at)

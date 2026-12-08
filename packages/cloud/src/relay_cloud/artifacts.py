"""The packages in the state bucket, which the functions are created and moved from."""

import hashlib
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from boto3.exceptions import Boto3Error
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from relay_cloud import prompts
from relay_cloud.errors import CloudError

PART_BYTES = 5 * 1024 * 1024
TRANSFER = TransferConfig(
    multipart_threshold=PART_BYTES, multipart_chunksize=PART_BYTES, max_concurrency=2
)
REPORT_SECONDS = 5.0
VERSION_ATTEMPTS = 6
VERSION_PAUSE_SECONDS = 5.0
LABELS = {"relay-api": "API package", "relay-broker": "token function's package"}
DROPPED = (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError)
METADATA = "sha256"


def _hash(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _signature(path: Path) -> tuple[int, int]:
    found = path.stat()
    return found.st_size, found.st_mtime_ns


def _head(s3: Any, bucket: str, key: str, account: str) -> dict[str, Any] | None:
    try:
        return dict(s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account))
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _real(found: dict[str, Any] | None) -> str | None:
    version = str((found or {}).get("VersionId") or "")
    return version if version and version != "null" else None


def _same(found: dict[str, Any], size: int, sha: str) -> bool:
    stored = (found.get("Metadata") or {}).get(METADATA)
    return stored == sha and found.get("ContentLength") == size


def _reason(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    if isinstance(error, DROPPED):
        return "the connection kept dropping"
    if isinstance(error, PermissionError):
        return "the package file could not be read"
    return type(error).__name__


def _mb(size: int) -> str:
    return f"{size / 1048576:.0f} MB"


class Progress:
    """Bytes sent so far, said every few seconds at a terminal and not at all without one. The
    transfer calls it from its own threads."""

    def __init__(self, total: int, *, shown: bool, every: float | None = None) -> None:
        self.total, self.sent, self.shown = total, 0, shown
        self.every = REPORT_SECONDS if every is None else every
        self._lock = threading.Lock()
        self._said = time.monotonic()

    def __call__(self, size: int) -> None:
        with self._lock:
            self.sent += size
            if self.shown and time.monotonic() - self._said >= self.every:
                self._said = time.monotonic()
                prompts.say(f"  {_mb(self.sent)} of {_mb(self.total)} sent.")


@contextmanager
def _stopping(label: str) -> Iterator[None]:
    """Says at once that Ctrl-C was heard. The transfer then waits for the parts in flight and
    aborts the upload, which another Ctrl-C must not cut short."""

    def stop(number: int, frame: Any) -> None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        prompts.say(
            f"Stopping the upload of the {label}, which can take a minute. No function got new code."
        )
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGINT, stop)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _send(
    s3: Any, bucket: str, package: Path, account: str, attempts: int, pause: float, name: str
) -> tuple[str, str]:
    label = LABELS.get(name, name)
    before = _signature(package)
    sha = _hash(package)
    key = f"artifacts/{name}-{sha[:12]}.zip"
    for attempt in range(attempts):
        found = _head(s3, bucket, key, account)
        if found is not None and _real(found) and _same(found, before[0], sha):
            return key, str(_real(found))
        prompts.say(f"Uploading the {label}, {_mb(before[0])}.")
        s3.upload_file(
            str(package),
            bucket,
            key,
            Config=TRANSFER,
            Callback=Progress(before[0], shown=prompts.interactive()),
            ExtraArgs={"ExpectedBucketOwner": account, "Metadata": {METADATA: sha}},
        )
        if _signature(package) != before:
            raise CloudError(
                f"The {label} changed on disk while I uploaded it, so I didn't use the upload. "
                "No function got new code. Run me again once it has stopped changing."
            )
        version = _real(_head(s3, bucket, key, account))
        if version:
            return key, version
        if attempt < attempts - 1:
            time.sleep(pause)
    raise CloudError(
        f"{bucket} gave the package no version id after {attempts} tries, so it may not be "
        "versioned yet. Run me again in a minute."
    )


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
    """The key and version id of the package, named `name`, uploaded in parts unless the object
    that is there is this package. `s3` should be a patient client.

    The object is stored with the package's SHA-256, and one that is there is reused only when it
    has the same hash and size. Anything else is uploaded again, which gives
    a new version. A bucket that has only just become versioned can store an upload with no
    version id for a while, so an upload that comes back without a real one is made again, up to
    `attempts` times.
    """
    label = LABELS.get(name, name)
    try:
        with _stopping(label):
            return _send(s3, bucket, package, account, attempts, pause, name)
    except (ClientError, BotoCoreError, Boto3Error, OSError) as error:
        raise CloudError(
            f"I couldn't upload the {label} to {bucket} ({_reason(error)}). No function got "
            "new code. Run me again; an upload that stopped halfway is started over."
        ) from None

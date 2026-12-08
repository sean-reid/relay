"""The packages in the state bucket, which the functions are created and moved from."""

import contextlib
import hashlib
import queue
import threading
import time
from pathlib import Path
from typing import Any

from boto3.exceptions import Boto3Error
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
WORKERS = 2
REPORT_SECONDS = 5.0
VERSION_ATTEMPTS = 6
VERSION_PAUSE_SECONDS = 5.0
LABELS = {"relay-api": "API package", "relay-broker": "token function's package"}
DROPPED = (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError)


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
    if isinstance(error, DROPPED):
        return "the connection kept dropping"
    return type(error).__name__


def _mb(size: int) -> str:
    return f"{size / 1048576:.0f} MB"


class Progress:
    """Bytes sent so far, said every few seconds at a terminal and not at all without one."""

    def __init__(self, total: int, *, shown: bool, every: float | None = None) -> None:
        self.total, self.sent, self.shown = total, 0, shown
        self.every = REPORT_SECONDS if every is None else every
        self._lock = threading.Lock()
        self._said = time.monotonic()

    def add(self, size: int) -> None:
        with self._lock:
            self.sent += size

    def report(self) -> None:
        if self.shown and time.monotonic() - self._said >= self.every:
            self._said = time.monotonic()
            prompts.say(f"  {_mb(self.sent)} of {_mb(self.total)} sent.")


def _worker(
    s3: Any,
    where: dict[str, str],
    package: Path,
    numbers: "queue.Queue[int]",
    done: dict[int, str],
    failed: list[BaseException],
    progress: Progress,
) -> None:
    with package.open("rb") as handle:
        while not failed:
            try:
                number = numbers.get_nowait()
            except queue.Empty:
                return
            handle.seek((number - 1) * PART_BYTES)
            body = handle.read(PART_BYTES)
            try:
                sent = s3.upload_part(PartNumber=number, Body=body, **where)
            except BaseException as error:
                failed.append(error)
                return
            done[number] = str(sent["ETag"])
            progress.add(len(body))


def _multipart(
    s3: Any, bucket: str, key: str, package: Path, account: str, progress: Progress
) -> None:
    """Sends the package in parts of PART_BYTES, two at a time, each part by itself: a part whose
    request fails is sent again, in the client's own retries, and no other part is. Whatever
    ends this early, even Ctrl-C, aborts the unfinished upload."""
    owner = {"ExpectedBucketOwner": account}
    upload_id = str(s3.create_multipart_upload(Bucket=bucket, Key=key, **owner)["UploadId"])
    where = {"Bucket": bucket, "Key": key, "UploadId": upload_id, **owner}
    count = -(-package.stat().st_size // PART_BYTES)
    numbers: queue.Queue[int] = queue.Queue()
    for number in range(1, count + 1):
        numbers.put(number)
    done: dict[int, str] = {}
    failed: list[BaseException] = []
    threads = [
        threading.Thread(
            target=_worker,
            args=(s3, where, package, numbers, done, failed, progress),
            daemon=True,
        )
        for _ in range(WORKERS)
    ]
    try:
        for thread in threads:
            thread.start()
        while any(thread.is_alive() for thread in threads):
            time.sleep(0.2)
            progress.report()
        if failed:
            raise failed[0]
        s3.complete_multipart_upload(
            MultipartUpload={"Parts": [{"PartNumber": n, "ETag": done[n]} for n in sorted(done)]},
            **where,
        )
    except BaseException:
        failed.append(KeyboardInterrupt())
        with contextlib.suppress(ClientError, BotoCoreError):
            s3.abort_multipart_upload(**where)
        raise


def _send(s3: Any, bucket: str, key: str, package: Path, account: str, label: str) -> None:
    size = package.stat().st_size
    prompts.say(f"Uploading the {label}, {_mb(size)}.")
    if size <= PART_BYTES:
        s3.put_object(
            Bucket=bucket, Key=key, Body=package.read_bytes(), ExpectedBucketOwner=account
        )
        return
    _multipart(s3, bucket, key, package, account, Progress(size, shown=prompts.interactive()))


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
    """The key and version id of the package, named `name`, uploaded in parts unless it is already
    there. `s3` should be a patient client, with many attempts and a long read timeout.

    A bucket that has only just become versioned can store an upload with no version id for a
    while, so an upload that comes back without a real one is made again, up to `attempts` times.
    """
    key = f"artifacts/{name}-{_digest(package)}.zip"
    label = LABELS.get(name, name)
    try:
        for attempt in range(attempts):
            version = _version(s3, bucket, key, account)
            if version:
                return key, version
            _send(s3, bucket, key, package, account, label)
            version = _version(s3, bucket, key, account)
            if version:
                return key, version
            if attempt < attempts - 1:
                time.sleep(pause)
    except KeyboardInterrupt:
        prompts.say(f"Stopped during the upload of the {label}. No function was changed.")
        raise
    except (ClientError, BotoCoreError, Boto3Error, OSError) as error:
        raise CloudError(
            f"I couldn't upload the {label} to {bucket} ({_reason(error)}). No function was "
            "changed. Run me again; an upload that stopped halfway is started over."
        ) from None
    raise CloudError(
        f"{bucket} gave the package no version id after {attempts} tries, so it may not be "
        "versioned yet. Run me again in a minute."
    )

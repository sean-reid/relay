"""Object-level S3 access under a deadline: retried requests, reads, conditional writes, deletes."""

import contextvars
import hashlib
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, BinaryIO

from relay_domain.bundle import BundleFile
from relay_store.budget import clip
from relay_store.errors import StoreError, StoreUnavailableError, UploadError
from relay_store.s3_errors import (
    ConflictError,
    ObjectMissingError,
    PreconditionError,
    mapped,
    transient,
    translate,
)
from relay_store.s3_uploads import DELETE_BATCH, b64, list_objects
from relay_store.upload_files import CHUNK

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

_ATTEMPTS = 4
_WORKERS = 8
_CONFLICT_RETRIES = 5


class S3Objects:
    """The objects of one bucket. Inside a `bounded` scope every request shares its deadline."""

    def __init__(self, bucket: str, client: "S3Client", deadline: float) -> None:
        self.bucket = bucket
        self.client = client
        self.deadline = deadline
        self._clock = threading.local()

    @contextmanager
    def bounded(self) -> Iterator[None]:
        """Give the enclosed work `deadline` seconds. A scope opened inside one shares it."""
        if getattr(self._clock, "deadline", None) is not None:
            yield
            return
        self._clock.deadline = clip(time.monotonic() + self.deadline)
        try:
            yield
        finally:
            self._clock.deadline = None

    def measure(self, key: str, sink: BinaryIO | None = None) -> tuple[int, str, str]:
        """Size and sha256 of what is stored, read back, with the ETag of the bytes read.

        The service checks the bytes against the checksum it recorded when it has one.
        """
        body = self.call(
            partial(self.client.get_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        )
        digest = hashlib.sha256()
        size = 0
        with mapped():
            for chunk in body["Body"].iter_chunks(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                if sink is not None:
                    sink.write(chunk)
        return size, digest.hexdigest(), body["ETag"]

    def intact(self, key: str, entry: BundleFile) -> bool:
        """Whether the object matches the index, by its stored SHA-256 or by reading it back."""
        try:
            head = self.call(
                partial(
                    self.client.head_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED"
                )
            )
        except ObjectMissingError:
            return False
        checksum = head.get("ChecksumSHA256")
        if checksum and head.get("ChecksumType") != "COMPOSITE" and "-" not in checksum:
            return checksum == b64(bytes.fromhex(entry.sha256))
        try:
            return self.measure(key)[:2] == (entry.size, entry.sha256)
        except ObjectMissingError:
            return False

    def put(self, key: str, data: bytes) -> None:
        self.call(
            partial(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ChecksumSHA256=b64(hashlib.sha256(data).digest()),
            )
        )

    def create(self, key: str, data: bytes) -> bytes | None:
        """Write the object unless it exists. None when written, else the bytes already there."""
        for attempt in range(_CONFLICT_RETRIES):
            self.check_deadline()
            try:
                self.call(
                    partial(
                        self.client.put_object,
                        Bucket=self.bucket,
                        Key=key,
                        Body=data,
                        IfNoneMatch="*",
                        ChecksumSHA256=b64(hashlib.sha256(data).digest()),
                    )
                )
            except PreconditionError:
                existing = self.read(key)
                if existing is not None:
                    return existing
            except ConflictError:
                time.sleep(0.05 * (attempt + 1))
            else:
                return None
        raise StoreUnavailableError(f"{key} is contended; retry")

    def get(self, key: str) -> bytes:
        def read() -> bytes:
            body = self.client.get_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            return bytes(body["Body"].read())

        return self.call(read)

    def read(self, key: str) -> bytes | None:
        try:
            return self.get(key)
        except ObjectMissingError:
            return None

    def keys(self, prefix: str) -> set[str]:
        return {item["Key"] for item in self.listing(prefix)}

    def listing(self, prefix: str) -> list[Any]:
        return list_objects(self.client, self.bucket, prefix)

    def delete(self, keys: set[str] | list[str]) -> None:
        ordered = sorted(keys)
        for start in range(0, len(ordered), DELETE_BATCH):
            batch: list[ObjectIdentifierTypeDef] = [
                {"Key": key} for key in ordered[start : start + DELETE_BATCH]
            ]
            response = self.call(
                partial(
                    self.client.delete_objects,
                    Bucket=self.bucket,
                    Delete={"Objects": batch, "Quiet": True},
                )
            )
            failures = response.get("Errors", [])
            if failures:
                raise StoreError(
                    f"could not delete {len(failures)} objects, starting with "
                    f"{failures[0].get('Key')}: {failures[0].get('Code')}"
                )

    def parallel[T, R](self, work: Callable[[T], R], items: Sequence[T]) -> list[R]:
        """Run `work` on each item, a few at a time, each under the caller's deadline and in a
        copy of the caller's context, so its store calls are counted and budgeted with the
        caller's. Threads that boto3's managed transfers start for large files are not covered.

        Every worker has stopped before this returns or raises, and a problem with the upload
        outranks the other failures it can cause."""
        deadline = getattr(self._clock, "deadline", None)

        def run(item: T) -> R:
            self._clock.deadline = deadline
            try:
                return work(item)
            finally:
                self._clock.deadline = None

        if len(items) < 2:
            return [work(item) for item in items]
        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            futures = [pool.submit(contextvars.copy_context().run, run, item) for item in items]
        errors = [error for future in futures if (error := future.exception()) is not None]
        if errors:
            raise next((error for error in errors if isinstance(error, UploadError)), errors[0])
        return [future.result() for future in futures]

    def check_deadline(self) -> None:
        deadline = getattr(self._clock, "deadline", None)
        if deadline is not None and time.monotonic() > deadline:
            raise StoreUnavailableError(f"the deadline of {self.deadline:g} seconds passed")

    def call[T](self, request: Callable[[], T]) -> T:
        """Run a request. Throttling and server errors are retried; the rest become StoreError."""
        for attempt in range(_ATTEMPTS):
            self.check_deadline()
            try:
                return request()
            except StoreError:
                raise
            except Exception as error:
                if attempt + 1 < _ATTEMPTS and transient(error):
                    time.sleep(0.1 * 2**attempt)
                    continue
                translated = translate(error)
                if translated is None:
                    raise
                raise translated from error
        raise AssertionError("unreachable")

"""Attempt evidence in an S3 bucket, one object per attempt.

Layout in the bucket:

    runs/<run id>/evidence/<task id>/<attempt id>.json

Key parts come from ids that match their shapes, never from an object's contents. An object
that is over the size cap, fails its checksum, is not a JSON object, or names other ids than
its key does is reported with no data on read.

Each public operation has a deadline: 10 seconds for a write or a read of one object (or the
caller's `within`), 120 for a read of a run or of every run. The deadline is checked before each
request and clips the pause between retries. A request already in flight is limited only by the
client's connect (2 s) and per-read (3 s) timeouts, not by a total, so an operation can pass its
deadline by the one request in flight.

Conditional writes rely on the bucket enforcing If-None-Match and If-Match; `ready` proves it.
"""

import base64
import contextlib
import contextvars
import hashlib
import re
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from functools import partial
from typing import TYPE_CHECKING, NamedTuple
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from relay_store.budget import clip
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.evidence import (
    ATTEMPT_ID,
    DAMAGED,
    FAILED,
    MAX_EVIDENCE_BYTES,
    RUN_ID,
    TASK_ID,
    UNAVAILABLE,
    Found,
    Stored,
    check_ids,
    check_size,
    names,
    parse,
)
from relay_store.s3_errors import ObjectMissingError, transient, translate

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_ATTEMPTS = 3
_PARALLEL = 16
_WRITE_SECONDS = 10.0
_READ_SECONDS = 120.0
_LOST = {409, 412}
_PROBE = "probe/conditional-writes-"
_PROVEN: set[tuple[str, str]] = set()
_KEY = re.compile(
    f"runs/(?P<run>{RUN_ID.pattern[1:-1]})/evidence/"
    f"(?P<task>{TASK_ID.pattern})/(?P<attempt>{ATTEMPT_ID.pattern})\\.json"
)


class Fetched(NamedTuple):
    """One object read from the bucket, and the ETag of the version that was read."""

    found: Found
    etag: str | None


class _Budget:
    def __init__(self, seconds: float) -> None:
        self.end = clip(time.monotonic() + seconds)

    def left(self) -> float:
        return self.end - time.monotonic()

    def check(self) -> None:
        if self.left() <= 0:
            raise StoreUnavailableError("the deadline passed")


class S3Evidence:
    """Evidence in `bucket`."""

    def __init__(
        self, bucket: str, client: "S3Client", read_seconds: float = _READ_SECONDS
    ) -> None:
        self.bucket = bucket
        self.client = client

    def write(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        data: bytes,
        *,
        within: float | None = None,
    ) -> None:
        check_ids(run_id, task_id, attempt_id)
        check_size(data)
        key = _key(run_id, task_id, attempt_id)
        self._call(partial(self._put, key, data), _Budget(within or _WRITE_SECONDS))

    def ready(self) -> None:
        """Once per process and bucket: write a throwaway key under `probe/` only if absent,
        twice, and require the second to be refused; then delete it. A bucket that accepts both
        does not enforce conditional writes, and nothing here may rely on them."""
        proven = (str(self.client.meta.endpoint_url), self.bucket)
        if proven in _PROVEN:
            return
        key = f"{_PROBE}{uuid4().hex}"
        budget = _Budget(_WRITE_SECONDS)
        absent = {"IfNoneMatch": "*"}
        try:
            first = self._call(partial(self._put, key, b"{}", absent), budget)
            second = self._call(partial(self._put, key, b"{}", absent), budget)
        finally:
            with contextlib.suppress(StoreError):
                self._call(partial(self.client.delete_object, Bucket=self.bucket, Key=key), budget)
        if not first or second:
            raise StoreError("the evidence bucket does not enforce conditional writes")
        _PROVEN.add(proven)

    def replace(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        data: bytes,
        version: str | None,
        *,
        within: float | None = None,
    ) -> bool:
        check_ids(run_id, task_id, attempt_id)
        check_size(data)
        self.ready()
        key = _key(run_id, task_id, attempt_id)
        condition = {"IfNoneMatch": "*"} if version is None else {"IfMatch": version}
        budget = _Budget(within or _WRITE_SECONDS)
        return self._call(partial(self._put, key, data, condition), budget)

    def read_one(
        self, run_id: str, task_id: str, attempt_id: str, *, within: float | None = None
    ) -> Stored | None:
        check_ids(run_id, task_id, attempt_id)
        try:
            return self._fetch(_key(run_id, task_id, attempt_id), _Budget(within or _WRITE_SECONDS))
        except ObjectMissingError:
            return None

    def read_all(self, run_id: str) -> Iterator[Found]:
        check_ids(run_id)
        yield from self._found(f"runs/{run_id}/evidence/")

    def read_every(self) -> Iterator[Found]:
        yield from self._found("runs/")

    def read_with[R](
        self, run_id: str | None, hit: Callable[[str, str, str, str], R | None]
    ) -> Iterator[R | Fetched]:
        """Every evidence object, of one run or of all, in key order. `hit` is given the run, task
        and attempt ids and the ETag a listing shows for a well-named key, and returns what stands
        for the object, or None to have it read."""
        if run_id:
            check_ids(run_id)
        budget = _Budget(_READ_SECONDS)
        prefix = f"runs/{run_id}/evidence/" if run_id else "runs/"
        try:
            listed = sorted(self._listed(prefix, budget))
        except Exception as error:
            yield Fetched(Found("", self._where(prefix), None, _reason(error)), None)
            return

        def one(item: tuple[str, str]) -> R | Fetched:
            key, etag = item
            match = _KEY.fullmatch(key)
            known = match and hit(match["run"], match["task"], match["attempt"], etag)
            return known if known is not None else self._fetched(key, budget)

        yield from _in_order(one, [item for item in listed if item[0].endswith(".json")])

    def _put(self, key: str, data: bytes, condition: dict[str, str] | None = None) -> bool:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType="application/json",
                ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
                **(condition or {}),  # type: ignore[arg-type]
            )
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = error.response.get("Error", {}).get("Code")
            gone = status == 404 and code in {"NoSuchKey", "404", "NotFound"}
            if condition and (status in _LOST or (gone and "IfMatch" in condition)):
                return False
            raise
        return True

    def _fetch(self, key: str, budget: _Budget) -> Stored:
        def get() -> Stored:
            response = self.client.get_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            stream = response["Body"]
            try:
                version = response.get("ETag", "")
                if response.get("ContentLength", 0) > MAX_EVIDENCE_BYTES:
                    return Stored(version, None)
                raw = stream.read(MAX_EVIDENCE_BYTES + 1)
                if len(raw) > MAX_EVIDENCE_BYTES or stream.read(1):
                    return Stored(version, None)
                return Stored(version, bytes(raw))
            finally:
                stream.close()

        try:
            return self._call(get, budget)
        except ObjectMissingError:
            raise
        except StoreError as error:
            raise StoreError(f"{self._where(key)}: {error}") from error

    def _found(self, prefix: str) -> Iterator[Found]:
        budget = _Budget(_READ_SECONDS)
        try:
            keys = sorted(self._keys(prefix, budget))
        except Exception as error:
            yield Found("", self._where(prefix), None, _reason(error))
            return
        wanted = [key for key in keys if key.endswith(".json")]
        yield from _in_order(lambda key: self._fetched(key, budget).found, wanted)

    def _fetched(self, key: str, budget: _Budget) -> Fetched:
        match = _KEY.fullmatch(key)
        if match is None:
            return Fetched(Found("", self._where(key), None, DAMAGED), None)
        where = self._where(key)
        try:
            stored = self._fetch(key, budget)
        except Exception as error:
            return Fetched(Found(match["run"], where, None, _reason(error)), None)
        data = None if stored.body is None else parse(stored.body)
        if data is None or not names(data, match["run"], match["task"], match["attempt"]):
            return Fetched(Found(match["run"], where, None, DAMAGED), None)
        return Fetched(Found(match["run"], where, data), stored.version)

    def _keys(self, prefix: str, budget: _Budget) -> list[str]:
        return [key for key, _ in self._listed(prefix, budget)]

    def _listed(self, prefix: str, budget: _Budget) -> list[tuple[str, str]]:
        def listing() -> list[tuple[str, str]]:
            pages = self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            return [
                (item["Key"], item.get("ETag", ""))
                for page in pages
                for item in page.get("Contents", [])
            ]

        return self._call(listing, budget)

    def _where(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def _call[T](self, request: Callable[[], T], budget: _Budget) -> T:
        """Run a request. Throttling, server errors, timeouts, and broken bodies are retried until
        the attempts or the deadline run out; any failure is a StoreError."""
        for attempt in range(_ATTEMPTS):
            budget.check()
            try:
                return request()
            except StoreError:
                raise
            except (ClientError, BotoCoreError, OSError) as error:
                last = attempt + 1 == _ATTEMPTS
                if not last and (transient(error) or isinstance(error, OSError)):
                    time.sleep(max(0.0, min(0.1 * 2**attempt, budget.left())))
                    continue
                raise (
                    translate(error) or StoreUnavailableError(f"S3 failed: {type(error).__name__}")
                ) from error
        raise AssertionError("unreachable")


_READERS = ThreadPoolExecutor(_PARALLEL, thread_name_prefix="evidence")


def _in_order[K, T](work: Callable[[K], T], keys: list[K]) -> Iterator[T]:
    """`work` over `keys` in order on the shared reader threads, so no more than `_PARALLEL`
    objects are in flight in the process, and no further ahead of the reader than twice that.
    Closing it cancels the queued reads and waits for those already running."""
    pending: deque[Future[T]] = deque()
    try:
        for key in keys:
            pending.append(_READERS.submit(contextvars.copy_context().run, work, key))
            if len(pending) >= 2 * _PARALLEL:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        for future in pending:
            future.cancel()
        wait(pending)


def _reason(error: Exception) -> str:
    return UNAVAILABLE if isinstance(error, StoreUnavailableError) else FAILED


def _key(run_id: str, task_id: str, attempt_id: str) -> str:
    return f"runs/{run_id}/evidence/{task_id}/{attempt_id}.json"

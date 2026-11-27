"""Attempt evidence in an S3 bucket, one object per attempt.

Layout in the bucket:

    runs/<run id>/evidence/<task id>/<attempt id>.json

Key parts come from ids that match their shapes, never from an object's contents. An object
that is over the size cap, fails its checksum, is not a JSON object, or names other ids than
its key does is reported with no data on read.

Each public operation has a deadline: 10 seconds for a write (or the caller's `within`), 120
for a read of one object, a run, or every run. A request already in flight when the deadline
passes ends within the client's own timeouts, so a write returns within the deadline plus
5 seconds when the client is built by `relay_store.clients.s3_evidence_client`.
"""

import base64
import hashlib
import re
import time
from collections.abc import Callable, Iterator
from functools import partial
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from relay_store.errors import StoreError
from relay_store.evidence import (
    ATTEMPT_ID,
    MAX_EVIDENCE_BYTES,
    RUN_ID,
    TASK_ID,
    Found,
    Stored,
    check_ids,
    check_size,
    names,
    parse,
)
from relay_store.s3 import ObjectMissingError, _transient, _translate

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_ATTEMPTS = 3
_WRITE_SECONDS = 10.0
_READ_SECONDS = 120.0
_LOST = {409, 412}
_KEY = re.compile(
    f"runs/(?P<run>{RUN_ID.pattern[1:-1]})/evidence/"
    f"(?P<task>{TASK_ID.pattern})/(?P<attempt>{ATTEMPT_ID.pattern})\\.json"
)


class _Budget:
    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        return self.end - time.monotonic()

    def check(self) -> None:
        if self.left() <= 0:
            raise StoreError("the deadline passed")


class S3Evidence:
    """Evidence in `bucket`."""

    def __init__(self, bucket: str, client: "S3Client") -> None:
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

    def replace(
        self, run_id: str, task_id: str, attempt_id: str, data: bytes, version: str | None
    ) -> bool:
        check_ids(run_id, task_id, attempt_id)
        check_size(data)
        key = _key(run_id, task_id, attempt_id)
        condition = {"IfNoneMatch": "*"} if version is None else {"IfMatch": version}
        return self._call(partial(self._put, key, data, condition), _Budget(_WRITE_SECONDS))

    def read_one(self, run_id: str, task_id: str, attempt_id: str) -> Stored | None:
        check_ids(run_id, task_id, attempt_id)
        try:
            return self._fetch(_key(run_id, task_id, attempt_id), _Budget(_WRITE_SECONDS))
        except ObjectMissingError:
            return None

    def read_all(self, run_id: str) -> Iterator[Found]:
        check_ids(run_id)
        yield from self._found(f"runs/{run_id}/evidence/")

    def read_every(self) -> Iterator[Found]:
        yield from self._found("runs/")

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
            if condition and status in _LOST:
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
        except StoreError:
            yield Found("", self._where(prefix), None)
            return
        for key in keys:
            if not key.endswith(".json"):
                continue
            match = _KEY.fullmatch(key)
            data = None if match is None else self._object(key, match, budget)
            yield Found(match["run"] if match else "", self._where(key), data)

    def _object(self, key: str, match: re.Match[str], budget: _Budget) -> dict[str, object] | None:
        try:
            raw = self._fetch(key, budget).body
        except StoreError:
            return None
        data = None if raw is None else parse(raw)
        if data is None or not names(data, match["run"], match["task"], match["attempt"]):
            return None
        return data

    def _keys(self, prefix: str, budget: _Budget) -> list[str]:
        def listing() -> list[str]:
            pages = self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            return [item["Key"] for page in pages for item in page.get("Contents", [])]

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
                if not last and (_transient(error) or not isinstance(error, ClientError)):
                    time.sleep(max(0.0, min(0.1 * 2**attempt, budget.left())))
                    continue
                raise (
                    _translate(error) or StoreError(f"S3 failed: {type(error).__name__}")
                ) from error
        raise AssertionError("unreachable")


def _key(run_id: str, task_id: str, attempt_id: str) -> str:
    return f"runs/{run_id}/evidence/{task_id}/{attempt_id}.json"

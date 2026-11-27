"""Attempt evidence in an S3 bucket, one object per attempt.

Layout in the bucket:

    runs/<run id>/evidence/<task id>/<attempt id>.json

Key parts come from ids that match their shapes, never from an object's contents. An object
that is over the size cap, is not a JSON object, or names other ids than its key does is
reported with no data on read.
"""

import base64
import hashlib
import re
import time
from collections.abc import Callable, Iterator
from functools import partial
from typing import TYPE_CHECKING, Any

from relay_domain.loading import load_json
from relay_store.errors import StoreError
from relay_store.evidence import (
    ATTEMPT_ID,
    MAX_EVIDENCE_BYTES,
    RUN_ID,
    TASK_ID,
    Found,
    check_ids,
    check_size,
)
from relay_store.s3 import _transient, _translate

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_ATTEMPTS = 3
_KEY = re.compile(
    f"runs/(?P<run>{RUN_ID.pattern[1:-1]})/evidence/"
    f"(?P<task>{TASK_ID.pattern})/(?P<attempt>{ATTEMPT_ID.pattern})\\.json"
)


class S3Evidence:
    """Evidence in `bucket`. The client should carry short timeouts and few retries, as
    `relay_store.clients.s3_client` builds it; each request is also retried here on throttling
    and server errors."""

    def __init__(self, bucket: str, client: "S3Client") -> None:
        self.bucket = bucket
        self.client = client

    def write(self, run_id: str, task_id: str, attempt_id: str, data: bytes) -> None:
        check_ids(run_id, task_id, attempt_id)
        check_size(data)
        self._call(
            partial(
                self.client.put_object,
                Bucket=self.bucket,
                Key=_key(run_id, task_id, attempt_id),
                Body=data,
                ContentType="application/json",
                ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
            )
        )

    def read_all(self, run_id: str) -> Iterator[Found]:
        if not RUN_ID.fullmatch(run_id):
            raise StoreError(f"{run_id[:80]!r} is not a run id")
        yield from self._found(f"runs/{run_id}/evidence/")

    def read_every(self) -> Iterator[Found]:
        yield from self._found("runs/")

    def held(self, run_id: str) -> frozenset[tuple[str, str]]:
        if not RUN_ID.fullmatch(run_id):
            raise StoreError(f"{run_id[:80]!r} is not a run id")
        held = set()
        for key in self._keys(f"runs/{run_id}/evidence/"):
            match = _shape(key)
            if match is not None:
                held.add((match["task"], match["attempt"]))
        return frozenset(held)

    def _found(self, prefix: str) -> Iterator[Found]:
        try:
            keys = sorted(self._keys(prefix))
        except StoreError:
            yield Found("", self._where(prefix), None)
            return
        for key in keys:
            if not key.endswith(".json"):
                continue
            match = _shape(key)
            data = None if match is None else self._object(key, match)
            yield Found(match["run"] if match else "", self._where(key), data)

    def _object(self, key: str, match: re.Match[str]) -> dict[str, Any] | None:
        try:
            body = self._call(
                partial(self.client.get_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            )
            if body.get("ContentLength", 0) > MAX_EVIDENCE_BYTES:
                return None
            raw = body["Body"].read(MAX_EVIDENCE_BYTES + 1)
            if len(raw) > MAX_EVIDENCE_BYTES:
                return None
            data = load_json(raw.decode("utf-8"))
        except (StoreError, ValueError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        ids = (match["run"], match["task"], match["attempt"])
        named = (data.get("run_id"), data.get("task_id"), data.get("attempt_id"))
        return data if named == ids else None

    def _keys(self, prefix: str) -> list[str]:
        def listing() -> list[str]:
            pages = self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            return [item["Key"] for page in pages for item in page.get("Contents", [])]

        return self._call(listing)

    def _where(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def _call[T](self, request: Callable[[], T]) -> T:
        """Run a request. Throttling and server errors are retried; the rest become StoreError."""
        for attempt in range(_ATTEMPTS):
            try:
                return request()
            except StoreError:
                raise
            except Exception as error:
                if attempt + 1 < _ATTEMPTS and _transient(error):
                    time.sleep(0.1 * 2**attempt)
                    continue
                translated = _translate(error)
                if translated is None:
                    raise
                raise translated from error
        raise AssertionError("unreachable")


def _key(run_id: str, task_id: str, attempt_id: str) -> str:
    return f"runs/{run_id}/evidence/{task_id}/{attempt_id}.json"


def _shape(key: str) -> re.Match[str] | None:
    return _KEY.fullmatch(key)

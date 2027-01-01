"""Submit a prepared bundle through the API: presigned PUTs straight to S3, then queue."""

import contextlib
import os
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import TypeAdapter, ValidationError

from relay_auth.netio import TooLargeError, send
from relay_cli import sentences
from relay_cli.bundle_read import plain, removed
from relay_cli.gates import LATER_FLAG
from relay_cli.prepare import added_files
from relay_cli.publishable import publishable
from relay_cli.remote import ApiClient, RemoteError, wait_seconds
from relay_cli.scope import read_handoff
from relay_cli.submit import GateError, SubmitError, check_gates, default_key, read_index
from relay_domain.bundle import BundleFile
from relay_domain.runs import IdempotencyKey

CONCURRENCY = 4
PUT_TRIES = 3
CHUNK = 1 << 20
PUT_TIMEOUT_SECONDS = 60
PUT_DEADLINE_SECONDS = 3600
_KEY = TypeAdapter(IdempotencyKey)


def submit(
    client: ApiClient,
    directory: Path,
    key: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    approve_ceiling: str | None = None,
    allow_unproven: bool = False,
    from_run: str | None = None,
    publish_later: bool = False,
    warn: Callable[[str], None] = lambda line: None,
) -> tuple[dict[str, Any], bool]:
    """Upload exactly the files `bundle.json` lists and queue the run. Returns the run and
    whether this call created it.

    Without `publish_later`, a run for a repository relay may not publish to is refused before
    anything is uploaded. When the API cannot say, `warn` is told and the run is queued."""
    index = read_index(directory)
    key = key or default_key(index)
    try:
        _KEY.validate_python(key)
    except ValidationError:
        raise SubmitError(
            ["the idempotency key is 1 to 255 printable characters with no spaces"]
        ) from None
    check_gates(directory, index, approve_ceiling, allow_unproven, from_run)
    try:
        found = client.json(
            "GET", "/runs/lookup", params={"key": key, "content_sha256": index.content_sha256}
        )
        return found["run"], False
    except RemoteError as error:
        if error.status != 404:
            raise
    problems = added_files(directory, index)
    if problems:
        raise SubmitError(problems)
    if not publish_later:
        _check_publishing(client, directory, warn)

    opened = client.json("POST", "/uploads", body={"index": index.model_dump(mode="json")})
    upload_id = opened["upload_id"]
    urls = {item["path"]: item for item in opened["files"]}
    try:
        problems = _put_all(client, directory, upload_id, index.files, urls, sleep)
        if problems:
            raise SubmitError(problems)
        created = _queue(client, key, upload_id, index.content_sha256)
    except BaseException:
        with contextlib.suppress(Exception):
            client.call("DELETE", f"/uploads/{upload_id}")
        raise
    return created["run"], bool(created["created"])


def _check_publishing(client: ApiClient, directory: Path, warn: Callable[[str], None]) -> None:
    manifest = read_handoff(directory)[0]
    if manifest is None:
        return
    repository = manifest.source.repository
    answer = publishable(client, repository)
    if not answer.configured:
        return
    if answer.allowed is None:
        warn(sentences.publishing_unchecked(repository))
    elif not answer.allowed:
        refusal = sentences.not_publishable(repository, answer.listed_as)
        raise GateError([f"{refusal} Pass {LATER_FLAG} to submit it now."])


def _queue(client: ApiClient, key: str, upload_id: str, content_sha256: str) -> dict[str, Any]:
    """Queue the run. An upload that is gone, because an earlier call finalized it, is queued
    by its content, which the API holds if that call got that far."""
    headers = {"Idempotency-Key": key}
    try:
        queued: dict[str, Any] = client.json(
            "POST",
            "/runs",
            body={"upload_id": upload_id, "content_sha256": content_sha256},
            headers=headers,
        )
    except RemoteError as error:
        if error.code != "unknown_upload":
            raise
        queued = client.json(
            "POST", "/runs", body={"content_sha256": content_sha256}, headers=headers
        )
    return queued


def _put_all(
    client: ApiClient,
    directory: Path,
    upload_id: str,
    files: tuple[BundleFile, ...],
    urls: dict[str, dict[str, Any]],
    sleep: Callable[[float], None],
) -> list[str]:
    """Send every file, four at a time. An interrupt drops the files not yet started and stops
    the retries of the rest."""
    stop = threading.Event()

    def one(entry: BundleFile) -> str | None:
        return put_file(client, directory, upload_id, entry, urls[entry.path], sleep, stop)

    pool = ThreadPoolExecutor(max_workers=CONCURRENCY)
    try:
        futures = [pool.submit(one, entry) for entry in files]
        results = [future.result() for future in futures]
    except BaseException:
        stop.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return [problem for problem in results if problem is not None]


def _open(path: Path) -> BinaryIO:
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")


def _chunks(path: Path, size: int, stop: threading.Event | None) -> Iterator[bytes]:
    left = size
    with _open(path) as file:
        while left > 0 and (chunk := file.read(min(CHUNK, left))):
            if stop is not None and stop.is_set():
                raise ConnectionError("interrupted")
            left -= len(chunk)
            yield chunk


def put_file(
    client: ApiClient,
    directory: Path,
    upload_id: str,
    entry: BundleFile,
    signed: dict[str, Any],
    sleep: Callable[[float], None],
    stop: threading.Event | None = None,
) -> str | None:
    """Send one file. Returns what is wrong with it, or None once S3 has stored it."""
    changed = f"{entry.path} changed after the bundle was prepared"
    refreshed = False
    status = 0
    for attempt in range(1, PUT_TRIES + 1):
        if stop is not None and stop.is_set():
            return f"{entry.path} was not uploaded"
        try:
            path = plain(directory, entry.path)
            if path.stat().st_size != entry.size:
                return changed
            status, wait = _send(path, entry, signed, stop)
        except ValueError as error:
            if removed(error):
                return f"{entry.path} was removed after the bundle was prepared"
            return f"{entry.path} is a symlink or goes through one"
        except FileNotFoundError:
            return f"{entry.path} was removed after the bundle was prepared"
        except OSError:
            return f"{entry.path} could not be read"
        if status == 200:
            return None
        if status == 400:
            return changed
        if status == 403 and not refreshed:
            refreshed = True
            try:
                again = client.json(
                    "POST", f"/uploads/{upload_id}/urls", body={"paths": [entry.path]}
                )
            except RemoteError:
                return f"{entry.path} could not get a fresh upload URL"
            signed = again["files"][0]
            continue
        if attempt < PUT_TRIES and status in (0, 403, 429, 500, 502, 503, 504):
            stop.wait(wait) if stop is not None else sleep(wait)
            continue
        break
    return f"{entry.path} could not be uploaded" + (f" (HTTP {status})" if status else "")


def _send(
    path: Path, entry: BundleFile, signed: dict[str, Any], stop: threading.Event | None
) -> tuple[int, float]:
    """One PUT. The status is 0 when nothing came back, and the wait is how long to hold off."""
    try:
        reply = send(
            "PUT",
            signed["url"],
            content=_chunks(path, entry.size, stop),
            headers={**signed["headers"], "Content-Length": str(entry.size)},
            deadline=PUT_DEADLINE_SECONDS,
            timeout=PUT_TIMEOUT_SECONDS,
        )
    except (ConnectionError, TooLargeError):
        return 0, 1.0
    return reply.status, max(1.0, wait_seconds(reply)) if reply.status in (429, 503) else 0.5

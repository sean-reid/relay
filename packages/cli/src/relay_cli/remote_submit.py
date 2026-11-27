"""Submit a prepared bundle through the API: presigned PUTs straight to S3, then queue."""

import contextlib
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from relay_auth.netio import TooLargeError, send
from relay_cli.remote import ApiClient, RemoteError, wait_seconds
from relay_cli.submit import SubmitError, added_files, default_key, read_index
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
) -> tuple[dict[str, Any], bool]:
    """Upload exactly the files `bundle.json` lists and queue the run. Returns the run and
    whether this call created it."""
    index = read_index(directory)
    key = key or default_key(index)
    try:
        _KEY.validate_python(key)
    except ValidationError:
        raise SubmitError(
            ["the idempotency key is 1 to 255 printable characters with no spaces"]
        ) from None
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

    opened = client.json("POST", "/uploads", body={"index": index.model_dump(mode="json")})
    upload_id = opened["upload_id"]
    urls = {item["path"]: item for item in opened["files"]}
    try:
        problems = _put_all(client, directory, upload_id, index.files, urls, sleep)
        if problems:
            raise SubmitError(problems)
        created = _queue(client, key, {"upload_id": upload_id}, index.content_sha256)
    except BaseException:
        with contextlib.suppress(RemoteError, OSError):
            client.call("DELETE", f"/uploads/{upload_id}")
        raise
    return created["run"], bool(created["created"])


def _queue(
    client: ApiClient, key: str, body: dict[str, str], content_sha256: str
) -> dict[str, Any]:
    """Queue the run. An upload already finalized by an earlier call is queued by its content."""
    try:
        queued: dict[str, Any] = client.json(
            "POST", "/runs", body=body, headers={"Idempotency-Key": key}
        )
    except RemoteError as error:
        if error.code != "unknown_upload" or "upload_id" not in body:
            raise
        queued = client.json(
            "POST",
            "/runs",
            body={"content_sha256": content_sha256},
            headers={"Idempotency-Key": key},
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
    def one(entry: BundleFile) -> str | None:
        return put_file(client, directory, upload_id, entry, urls[entry.path], sleep)

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = list(pool.map(one, files))
    return [problem for problem in results if problem is not None]


def _chunks(path: Path, size: int) -> Iterator[bytes]:
    left = size
    with path.open("rb") as file:
        while left > 0 and (chunk := file.read(min(CHUNK, left))):
            left -= len(chunk)
            yield chunk


def put_file(
    client: ApiClient,
    directory: Path,
    upload_id: str,
    entry: BundleFile,
    signed: dict[str, Any],
    sleep: Callable[[float], None],
) -> str | None:
    """Send one file. Returns what is wrong with it, or None once S3 has stored it."""
    path = directory / entry.path
    changed = f"{entry.path} changed after the bundle was prepared"
    refreshed = False
    status = 0
    for attempt in range(1, PUT_TRIES + 1):
        try:
            if path.stat().st_size != entry.size:
                return changed
            status, wait = _send(path, entry, signed)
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
            sleep(wait)
            continue
        break
    return f"{entry.path} could not be uploaded" + (f" (HTTP {status})" if status else "")


def _send(path: Path, entry: BundleFile, signed: dict[str, Any]) -> tuple[int, float]:
    """One PUT. The status is 0 when nothing came back, and the wait is how long to hold off."""
    try:
        reply = send(
            "PUT",
            signed["url"],
            content=_chunks(path, entry.size),
            headers={**signed["headers"], "Content-Length": str(entry.size)},
            deadline=PUT_DEADLINE_SECONDS,
            timeout=PUT_TIMEOUT_SECONDS,
        )
    except (ConnectionError, TooLargeError):
        return 0, 1.0
    return reply.status, max(1.0, wait_seconds(reply)) if reply.status in (429, 503) else 0.5

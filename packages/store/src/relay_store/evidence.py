"""Attempt evidence: one JSON object per attempt, read back as data that may be damaged.

The file store keeps it under each run's scratch directory. The cloud store keeps it in a
bucket (evidence_s3), so every machine's attempts count toward a report and the month limit.
"""

import hashlib
import os
import re
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.loading import load_json
from relay_store import fsio
from relay_store.errors import StoreError
from relay_store.scratch import Scratch

EVIDENCE_DIRECTORY = "evidence"
PROVISIONAL_DETAIL = "the attempt did not finish; the most it could spend is counted as held"
NOT_STARTED = "not_started"
FUNDS_HELD = "funds_held"
MAX_EVIDENCE_BYTES = 1 << 20
MAX_KEY_BYTES = 1024
RUN_ID = re.compile(RUN_ID_PATTERN)
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ATTEMPT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}-[0-9]{1,9}")
_LONGEST_TASK = "t" * 63
_LONGEST_ATTEMPT = "t" * 63 + "-999999999"
_UNREADABLE = "unreadable"
DAMAGED = "damaged"
UNAVAILABLE = "unavailable"
FAILED = "failed"


class Found(NamedTuple):
    """One evidence object: the run it belongs to, where it lives, and its JSON object or None
    when it cannot be used. `reason` says why: "damaged" for bytes that are not usable,
    "unavailable" when the store could not be read right now, so the object may be fine, and
    "failed" when the store refused the read for a reason retrying will not change."""

    run_id: str
    where: str
    data: dict[str, Any] | None
    reason: str | None = None


class Stored(NamedTuple):
    """One attempt's object as it stands: its version, and its bytes or None when they cannot
    be used (over the cap, unreadable, or failing their checksum)."""

    version: str
    body: bytes | None


class EvidenceStore(Protocol):
    """Where attempt evidence is kept. Reads report an object that cannot be used with
    `data` None, never leave it out, so a spend limit can refuse."""

    def write(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        data: bytes,
        *,
        within: float | None = None,
    ) -> None:
        """Keep one attempt's evidence JSON, replacing an earlier write of the same attempt.
        `within` caps the seconds the call may spend retrying."""

    def ready(self) -> None:
        """Refuse with a StoreError if the store cannot do what `replace` relies on."""

    def read_one(
        self, run_id: str, task_id: str, attempt_id: str, *, within: float | None = None
    ) -> Stored | None:
        """One attempt's object, or None when there is none."""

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
        """Keep `data` only if the attempt's object is still the one `version` names, or, with
        None, only if there is none. False when another writer got there first or the object
        is gone."""

    def read_all(self, run_id: str) -> Iterator[Found]:
        """Every evidence object of one run."""

    def read_every(self) -> Iterator[Found]:
        """Every evidence object of every run."""


@contextmanager
def reading[T](items: Iterable[T]) -> Iterator[Iterator[T]]:
    """Iterate `items` and close the iterator when the block ends, however it ends, so a reader
    that stops early or raises leaves no read of a store behind."""
    iterator = iter(items)
    try:
        yield iterator
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()


def check_ids(run_id: str, task_id: str | None = None, attempt_id: str | None = None) -> None:
    """Refuse an id that is not a run id, task slug, or attempt id, and a set of ids whose key
    would pass the 1024 bytes an object key may have."""
    for name, value, shape in (
        ("run id", run_id, RUN_ID),
        ("task id", task_id, TASK_ID),
        ("attempt id", attempt_id, ATTEMPT_ID),
    ):
        if value is not None and not shape.fullmatch(value):
            raise StoreError(f"{value[:80]!r} is not a {name}")
    key = f"runs/{run_id}/evidence/{task_id or _LONGEST_TASK}/{attempt_id or _LONGEST_ATTEMPT}.json"
    if len(key.encode()) > MAX_KEY_BYTES:
        raise StoreError(f"the run id {run_id[:20]!r}... is too long for an object key")


def check_size(data: bytes) -> None:
    if len(data) > MAX_EVIDENCE_BYTES:
        raise StoreError(f"evidence is {len(data)} bytes; the limit is {MAX_EVIDENCE_BYTES}")


def parse(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in `raw`, or None when it is not UTF-8 JSON holding an object."""
    try:
        data = load_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def names(data: dict[str, Any], run_id: str, task_id: str, attempt_id: str) -> bool:
    """Whether the object says it belongs to these ids."""
    return (data.get("run_id"), data.get("task_id"), data.get("attempt_id")) == (
        run_id,
        task_id,
        attempt_id,
    )


def evidence_name(raw: str) -> str:
    """A file name for an id: a readable lower-case prefix plus a hash of the raw id, so names
    are never dot-only, never collide across case, and differ whenever the ids do."""
    prefix = re.sub(r"[^a-z0-9_-]", "_", raw.lower())[:40]
    return f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def evidence_stem(directory: Path, run_id: str, task_id: str, attempt_id: str) -> Path:
    """The path, without its suffix, of one attempt's files under a run's evidence directory."""
    return directory / evidence_name(run_id) / evidence_name(f"{task_id}-{attempt_id}")


class FileEvidence:
    """Evidence as `runs/<run id>/evidence/` under the scratch root. It serves one machine:
    `replace` compares and then writes with no lock across processes."""

    def __init__(self, scratch: Scratch) -> None:
        self.scratch = scratch

    def _directory(self, run_id: str) -> Path:
        return self.scratch.run_directory(run_id) / EVIDENCE_DIRECTORY

    def _target(self, run_id: str, task_id: str, attempt_id: str) -> Path:
        stem = evidence_stem(self._directory(run_id), run_id, task_id, attempt_id)
        return stem.with_name(stem.name + ".json")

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
        target = self._target(run_id, task_id, attempt_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.read_bytes() == data:
            return
        fsio.replace(target, data)

    def ready(self) -> None:
        return None

    def read_one(
        self, run_id: str, task_id: str, attempt_id: str, *, within: float | None = None
    ) -> Stored | None:
        check_ids(run_id, task_id, attempt_id)
        target = self._target(run_id, task_id, attempt_id)
        if not os.path.lexists(target):
            return None
        raw = read_bytes(target)
        return Stored(_UNREADABLE if raw is None else hashlib.sha256(raw).hexdigest(), raw)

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
        target = self._target(run_id, task_id, attempt_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        current = self.read_one(run_id, task_id, attempt_id)
        if (current.version if current else None) != version:
            return False
        fsio.replace(target, data)
        return True

    def read_all(self, run_id: str) -> Iterator[Found]:
        check_ids(run_id)
        for path, data in read_evidence(self._directory(run_id)):
            yield Found(run_id, str(path), data, None if data is not None else DAMAGED)

    def read_every(self) -> Iterator[Found]:
        for run_id, path, raw in self.read_files():
            data = None if raw is None else parse(raw)
            yield Found(run_id, path, data, None if data is not None else DAMAGED)

    def read_files(self) -> Iterator[tuple[str, str, bytes | None]]:
        """Every run's evidence files under the scratch root as bytes, with the id of the run
        whose directory holds each, or None for one that cannot be used."""
        runs = self.scratch.runs
        try:
            with os.scandir(runs) as scan:
                directories = sorted(
                    (entry for entry in scan if entry.is_dir(follow_symlinks=False)),
                    key=lambda entry: entry.name,
                )
        except FileNotFoundError:
            return
        except OSError:
            yield "", str(runs), None
            return
        for run in directories:
            for path, raw in walk(self._directory(run.name)):
                yield run.name, str(path), raw


def read_evidence(directory: Path) -> Iterator[tuple[Path, dict[str, Any] | None]]:
    """Each `*.json` under `directory` with its JSON object, or None when it cannot be used."""
    for path, raw in walk(directory):
        yield path, None if raw is None else parse(raw)


def walk(directory: Path) -> Iterator[tuple[Path, bytes | None]]:
    """Each `*.json` under `directory` with its bytes, or None when they cannot be used.

    A directory that does not exist holds nothing. Anything that cannot be listed or read is
    reported with None, so a caller can tell that spend may be missing: a directory that cannot
    be listed, a `*.json` that is not a regular file within the size cap, and any other entry
    that is not a regular file or a directory, such as a fifo or a link. A regular file is
    opened without following links and without waiting on a writer.
    """
    try:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
    except FileNotFoundError:
        return
    except OSError:
        yield directory, None
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            regular = entry.is_file(follow_symlinks=False)
            plain_directory = entry.is_dir(follow_symlinks=False)
        except OSError:
            yield path, None
            continue
        if path.suffix == ".json":
            yield path, read_bytes(path) if regular else None
        elif plain_directory:
            yield from walk(path)
        elif not regular:
            yield path, None


def read_bytes(path: Path, limit: int = MAX_EVIDENCE_BYTES) -> bytes | None:
    """A regular file's bytes, or None when it is not one, is over `limit`, or cannot be read."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            raw = handle.read(limit + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return raw if len(raw) <= limit else None

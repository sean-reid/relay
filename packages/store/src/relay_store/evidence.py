"""Attempt evidence: one JSON object per attempt, read back as data that may be damaged.

The file store keeps it under each run's scratch directory. The cloud store keeps it in a
bucket (evidence_s3), so every machine's attempts count toward a report and the month limit.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.loading import load_json
from relay_store import fsio
from relay_store.errors import StoreError
from relay_store.scratch import Scratch

EVIDENCE_DIRECTORY = "evidence"
MAX_EVIDENCE_BYTES = 1 << 20
RUN_ID = re.compile(RUN_ID_PATTERN)
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ATTEMPT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}-[0-9]{1,9}")


class Found(NamedTuple):
    """One evidence object: the run it belongs to, where it lives, and its JSON object or None
    when it cannot be used."""

    run_id: str
    where: str
    data: dict[str, Any] | None


class EvidenceStore(Protocol):
    """Where attempt evidence is kept. Reads report an object that cannot be used with
    `data` None, never leave it out, so a spend limit can refuse."""

    def write(self, run_id: str, task_id: str, attempt_id: str, data: bytes) -> None:
        """Keep one attempt's evidence JSON, replacing an earlier write of the same attempt."""

    def read_all(self, run_id: str) -> Iterator[Found]:
        """Every evidence object of one run."""

    def read_every(self) -> Iterator[Found]:
        """Every evidence object of every run."""

    def held(self, run_id: str) -> frozenset[tuple[str, str]]:
        """The (task id, attempt id) pairs this run has evidence for."""


def check_ids(run_id: str, task_id: str, attempt_id: str) -> None:
    """Refuse an id that is not a run id, task slug, or attempt id."""
    for name, value, shape in (
        ("run id", run_id, RUN_ID),
        ("task id", task_id, TASK_ID),
        ("attempt id", attempt_id, ATTEMPT_ID),
    ):
        if not shape.fullmatch(value):
            raise StoreError(f"{value[:80]!r} is not a {name}")


def check_size(data: bytes) -> None:
    if len(data) > MAX_EVIDENCE_BYTES:
        raise StoreError(f"evidence is {len(data)} bytes; the limit is {MAX_EVIDENCE_BYTES}")


def evidence_name(raw: str) -> str:
    """A file name for an id: a readable lower-case prefix plus a hash of the raw id, so names
    are never dot-only, never collide across case, and differ whenever the ids do."""
    prefix = re.sub(r"[^a-z0-9_-]", "_", raw.lower())[:40]
    return f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def evidence_stem(directory: Path, run_id: str, task_id: str, attempt_id: str) -> Path:
    """The path, without its suffix, of one attempt's files under a run's evidence directory."""
    return directory / evidence_name(run_id) / evidence_name(f"{task_id}-{attempt_id}")


class FileEvidence:
    """Evidence as `runs/<run id>/evidence/` under the scratch root."""

    def __init__(self, scratch: Scratch) -> None:
        self.scratch = scratch

    def write(self, run_id: str, task_id: str, attempt_id: str, data: bytes) -> None:
        check_ids(run_id, task_id, attempt_id)
        check_size(data)
        directory = self.scratch.run_directory(run_id) / EVIDENCE_DIRECTORY
        stem = evidence_stem(directory, run_id, task_id, attempt_id)
        target = stem.with_name(stem.name + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.read_bytes() == data:
            return
        fsio.replace(target, data)

    def read_all(self, run_id: str) -> Iterator[Found]:
        directory = self.scratch.run_directory(run_id) / EVIDENCE_DIRECTORY
        for path, data in read_evidence(directory):
            yield Found(run_id, str(path), data)

    def read_every(self) -> Iterator[Found]:
        """Every run's evidence under the scratch root, with the id of the run whose directory
        holds it."""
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
            yield Found("", str(runs), None)
            return
        for run in directories:
            yield from self.read_all(run.name)

    def held(self, run_id: str) -> frozenset[tuple[str, str]]:
        return frozenset(
            (data["task_id"], data["attempt_id"])
            for _, _, data in self.read_all(run_id)
            if data is not None
            and isinstance(data.get("task_id"), str)
            and isinstance(data.get("attempt_id"), str)
        )


def upload_missing(local: FileEvidence, remote: EvidenceStore) -> list[str]:
    """Copy each local evidence object the remote store lacks, and name every one that stays
    behind: a local file that cannot be used, or an upload that failed.

    An object is present when the remote holds its run, task, and attempt ids, so running this
    again copies nothing it already copied. With a file store the local files are the store.
    """
    if isinstance(remote, FileEvidence) and remote.scratch.root == local.scratch.root:
        return []
    behind: list[str] = []
    held: dict[str, frozenset[tuple[str, str]]] = {}
    for run_id, where, data in local.read_every():
        task, attempt = (data or {}).get("task_id"), (data or {}).get("attempt_id")
        if data is None or not isinstance(task, str) or not isinstance(attempt, str):
            behind.append(where)
            continue
        try:
            check_ids(run_id, task, attempt)
            if run_id not in held:
                held[run_id] = remote.held(run_id)
            if (task, attempt) not in held[run_id]:
                remote.write(run_id, task, attempt, (json.dumps(data, indent=2) + "\n").encode())
        except (StoreError, OSError):
            behind.append(where)
    return behind


def read_evidence(directory: Path) -> Iterator[tuple[Path, dict[str, Any] | None]]:
    """Each `*.json` under `directory` with its JSON object, or None when it cannot be used.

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
            yield path, _read(path) if regular else None
        elif plain_directory:
            yield from read_evidence(path)
        elif not regular:
            yield path, None


def _read(path: Path) -> dict[str, Any] | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EVIDENCE_BYTES:
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = load_json(handle.read(MAX_EVIDENCE_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(descriptor)
    return data if isinstance(data, dict) else None

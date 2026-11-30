"""The request journals an attempt's gateway writes, one file beside each evidence file."""

import contextlib
import fcntl
import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from relay_gateway.admission import attempt_ids, attempt_scope
from relay_gateway.journal import header
from relay_store import fsio
from relay_store.evidence import evidence_stem

SUFFIX = ".requests.jsonl"


def journal_beside(stem: Path) -> Path:
    """The journal of the attempt whose evidence file is `<stem>.json`."""
    return stem.with_name(stem.name + SUFFIX)


def full_sync(descriptor: int) -> None:
    """Flush to stable storage: on macOS `fsync` stops at the drive's cache, `F_FULLFSYNC` does not."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
        except OSError:
            os.fsync(descriptor)
        else:
            return
    os.fsync(descriptor)


class AttemptJournals:
    """Journals under a run's evidence directory: one given, or the one `evidence_dir` names for
    each run. Satisfies `relay_gateway.journal.Journal`."""

    def __init__(self, evidence_dir: Path | Callable[[str], Path]) -> None:
        self._directory = evidence_dir if callable(evidence_dir) else lambda _: evidence_dir
        self._lock = threading.Lock()

    def path(self, run_id: str, task_id: str, attempt_id: str) -> Path:
        stem = evidence_stem(self._directory(run_id), run_id, task_id, attempt_id)
        return journal_beside(stem)

    def open(self, run_id: str, task_id: str, attempt_id: str, limit_nanos: int) -> Path:
        """Create the attempt's journal with its header, synced along with its directory.

        Refuses an attempt that already has one, so no journal holds two attempts' lines.
        """
        path = self.path(run_id, task_id, attempt_id)
        line = _line(header(attempt_scope(run_id, task_id, attempt_id), limit_nanos))
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o644)
        try:
            _write(descriptor, line)
            full_sync(descriptor)
        finally:
            os.close(descriptor)
        fsio.sync(path.parent)
        return path

    def append(
        self, attempt_scope: str, entry: Mapping[str, Any], *, durable: bool = False
    ) -> None:
        """Add a line to an opened journal. Only a `durable` line is synced before returning.

        A failed write or sync cuts the file back to its size before the line, under the lock
        that serialises every append, so no other writer's line is cut with it.
        """
        path = self.path(*attempt_ids(attempt_scope))
        line = _line(entry)
        with self._lock:
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            try:
                size = os.fstat(descriptor).st_size
                try:
                    _write(descriptor, line)
                    if durable:
                        full_sync(descriptor)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.ftruncate(descriptor, size)
                    raise
            finally:
                os.close(descriptor)


def _line(entry: Mapping[str, Any]) -> bytes:
    return (json.dumps(entry, separators=(",", ":")) + "\n").encode()


def _write(descriptor: int, line: bytes) -> None:
    view = memoryview(line)
    while view:
        view = view[os.write(descriptor, view) :]

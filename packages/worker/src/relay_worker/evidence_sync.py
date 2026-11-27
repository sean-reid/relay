"""Copying a machine's local evidence into the store, so spend counts what every machine held."""

import time
from typing import Any, NamedTuple

from relay_store.errors import StoreError
from relay_store.evidence import (
    EvidenceStore,
    FileEvidence,
    Found,
    check_ids,
    names,
    parse,
)
from relay_worker.sdk_worker import PROVISIONAL_DETAIL

_TRIES = 4
SYNC_SECONDS = 30.0
_STEP_SECONDS = 10.0


class Behind(NamedTuple):
    """What the sync could not settle: files that cannot be trusted at all, and files that are
    readable but are not in the store."""

    unusable: list[str]
    unsent: list[Found]


def is_final(data: dict[str, Any]) -> bool:
    return data.get("detail") != PROVISIONAL_DETAIL


def upload_missing(
    local: FileEvidence, remote: FileEvidence | EvidenceStore, seconds: float = SYNC_SECONDS
) -> Behind:
    """Bring each local evidence file into the store, comparing it with what the store holds.

    A file the store lacks is written only if the key is still absent. A store object that
    cannot be used, or that is provisional while the file is final, is replaced only if it is
    still the object that was read. A provisional file never replaces anything. Two different
    final records for one attempt are not settled: the file is reported unusable so spend
    refuses. A file that is not an object naming its own run, task, and attempt is unusable;
    one that could not be uploaded is reported with its contents, so it can still be counted.
    With a file store the local files are the store.

    The whole sync has `seconds` to run. No file is started once they are spent, and each store
    call is given only what is left, so the sync ends within `seconds` plus one request in
    flight. Every readable file not reached is reported unsent.
    """
    behind = Behind([], [])
    end = time.monotonic() + seconds
    if isinstance(remote, FileEvidence) and remote.scratch.root == local.scratch.root:
        return behind
    for run_id, where, raw in local.read_files():
        data = None if raw is None else parse(raw)
        task, attempt = (data or {}).get("task_id"), (data or {}).get("attempt_id")
        if raw is None or data is None or not isinstance(task, str) or not isinstance(attempt, str):
            behind.unusable.append(where)
            continue
        try:
            check_ids(run_id, task, attempt)
        except StoreError:
            behind.unusable.append(where)
            continue
        if not names(data, run_id, task, attempt):
            behind.unusable.append(where)
            continue
        if time.monotonic() >= end:
            behind.unsent.append(Found(run_id, where, data))
            continue
        try:
            settled = _settle(remote, run_id, task, attempt, raw, data, end)
        except (StoreError, OSError):
            behind.unsent.append(Found(run_id, where, data))
            continue
        if not settled:
            behind.unusable.append(where)
    return behind


def _settle(
    remote: EvidenceStore,
    run_id: str,
    task: str,
    attempt: str,
    raw: bytes,
    data: dict[str, Any],
    end: float,
) -> bool:
    """False when the store holds a different final record for the attempt."""
    for _ in range(_TRIES):
        within = max(0.1, min(end - time.monotonic(), _STEP_SECONDS))
        stored = remote.read_one(run_id, task, attempt, within=within)
        version = None
        if stored is not None:
            version = stored.version
            theirs = None if stored.body is None else parse(stored.body)
            if theirs is not None and names(theirs, run_id, task, attempt):
                if stored.body == raw or not is_final(data):
                    return True
                if is_final(theirs):
                    return False
        within = max(0.1, min(end - time.monotonic(), _STEP_SECONDS))
        if remote.replace(run_id, task, attempt, raw, version, within=within):
            return True
    raise StoreError(f"evidence for {attempt} is being written by another process")

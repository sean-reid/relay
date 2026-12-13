"""Keeping and reading back the bundles of accepted and rejected commits."""

import sys
import tempfile
from collections.abc import Container, Iterable
from pathlib import Path

from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.tasks import AttemptRecord, CheckRecord, KeptBundle, TaskRecord
from relay_store.bundles import (
    MAX_ATTEMPT_BUNDLE_BYTES,
    MAX_LOG_BYTES,
    BundleDamagedError,
    Bundles,
)
from relay_store.errors import StoreError
from relay_store.gitio import GitError


def keep_bundle(
    workspace: Workspace, bundles: Bundles, run_id: str, task_id: str, commit: str, source: str
) -> KeptBundle | None:
    """Store a bundle of `commit` and what it needs beyond `source`, and return what the task
    record keeps of it.

    A failure is told on stderr and returns None, so the task is accepted with no bundle and a
    later run treats it as open.
    """
    try:
        with tempfile.TemporaryDirectory(dir=_staging(workspace)) as staging:
            path = Path(staging) / "task.bundle"
            workspace.write_bundle(f"task/{task_id}", commit, source, path)
            return bundles.keep(run_id, task_id, path)
    except (StoreError, GitError, WorkspaceError, OSError) as error:
        print(
            f"run {run_id}: no bundle of task {task_id} was kept, so it cannot be carried "
            f"into a later run: {error}",
            file=sys.stderr,
        )
        return None


NOTE_BYTES = 200


def keep_attempt_bundle(
    workspace: Workspace, bundles: Bundles, run_id: str, attempt: AttemptRecord, source: str
) -> KeptBundle | None:
    """Store a bundle of the attempt's candidate commit and what it needs beyond `source`, and
    return what the attempt record keeps of it. None when the attempt has no candidate, or when
    a failure is told on stderr: the attempt is rejected all the same, and cannot be opened
    locally."""
    commit = attempt.result.candidate_commit if attempt.result else None
    if commit is None:
        return None
    try:
        with tempfile.TemporaryDirectory(dir=_staging(workspace)) as staging:
            path = Path(staging) / "attempt.bundle"
            workspace.write_bundle(f"attempt/{attempt.attempt_id}", commit, source, path)
            if (size := path.stat().st_size) > MAX_ATTEMPT_BUNDLE_BYTES:
                print(
                    f"run {run_id}: no bundle of attempt {attempt.attempt_id} was kept: it is "
                    f"{size} bytes and the cap is {MAX_ATTEMPT_BUNDLE_BYTES}, so it cannot be "
                    "opened locally",
                    file=sys.stderr,
                )
                return None
            return bundles.keep_attempt(run_id, attempt.attempt_id, path)
    except (StoreError, GitError, WorkspaceError, OSError) as error:
        print(
            f"run {run_id}: no bundle of attempt {attempt.attempt_id} was kept, so it cannot be "
            f"opened locally: {error}",
            file=sys.stderr,
        )
        return None


def keep_check_logs(
    bundles: Bundles,
    run_id: str,
    attempt_id: str,
    checks: Iterable[CheckRecord],
    directory: Path,
    held_out: Container[str],
) -> None:
    """Store the log of each check that wrote one, so it can be read after this machine is gone.
    A check that holds out files has its log kept nowhere. A log over MAX_LOG_BYTES keeps its
    tail behind a line that says so. A failure is told on stderr."""
    for record in checks:
        if record.output is None or record.check_id in held_out:
            continue
        try:
            data = _tail(directory / record.output)
            if data is not None:
                bundles.keep_log(run_id, attempt_id, record.check_id, data)
        except (StoreError, OSError) as error:
            print(
                f"run {run_id}: the log of check {record.check_id} of attempt {attempt_id} "
                f"was not kept: {error}",
                file=sys.stderr,
            )


def _tail(log: Path) -> bytes | None:
    if not log.is_file() or log.is_symlink():
        return None
    size = log.stat().st_size
    if size <= MAX_LOG_BYTES:
        return log.read_bytes()
    kept = MAX_LOG_BYTES - NOTE_BYTES
    note = f"relay: the first {size - kept} of the log's {size} bytes are cut\n".encode()
    with log.open("rb") as handle:
        handle.seek(size - kept)
        return note + handle.read()


def restore_bundle(workspace: Workspace, bundles: Bundles, record: TaskRecord) -> bool:
    """Import the task's accepted commit into the workspace from its stored bundle.

    False when the record names no bundle, the store has none, its bytes are not the ones kept,
    or it does not hold the accepted commit. The workspace must already hold the run's source commit.
    """
    if record.bundle is None or record.accepted_commit is None:
        return False
    return restore(workspace, bundles, record.run_id, record.bundle, record.accepted_commit)


def restore(
    workspace: Workspace, bundles: Bundles, run_id: str, kept: KeptBundle, commit: str
) -> bool:
    """Import `commit` from the bundle `kept` that `run_id` holds."""
    with tempfile.TemporaryDirectory(dir=_staging(workspace)) as staging:
        path = Path(staging) / "task.bundle"
        try:
            if not bundles.fetch(run_id, kept, path):
                return False
        except BundleDamagedError:
            return False
        try:
            workspace.import_bundle(path, commit)
        except WorkspaceError:
            return False
    return True


def _staging(workspace: Workspace) -> Path:
    workspace.root.mkdir(parents=True, exist_ok=True)
    return workspace.root

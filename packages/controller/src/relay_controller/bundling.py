"""Keeping and reading back the bundles of accepted and rejected commits."""

import sys
import tempfile
from pathlib import Path

from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.tasks import AttemptRecord, KeptBundle, TaskRecord
from relay_store.bundles import BundleDamagedError, Bundles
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
            return bundles.keep_attempt(run_id, attempt.attempt_id, path)
    except (StoreError, GitError, WorkspaceError, OSError) as error:
        print(
            f"run {run_id}: no bundle of attempt {attempt.attempt_id} was kept, so it cannot be "
            f"opened locally: {error}",
            file=sys.stderr,
        )
        return None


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

"""Keeping and reading back the bundle of an accepted task's commit."""

import sys
import tempfile
from pathlib import Path

from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.tasks import TaskRecord
from relay_store.bundles import Bundles
from relay_store.errors import StoreError
from relay_store.gitio import GitError


def keep_bundle(
    workspace: Workspace, bundles: Bundles, run_id: str, task_id: str, commit: str, source: str
) -> str | None:
    """Store a bundle of `commit` and what it needs beyond `source`, and return its name.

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


def restore_bundle(workspace: Workspace, bundles: Bundles, record: TaskRecord) -> bool:
    """Import the task's accepted commit into the workspace from its stored bundle.

    False when the record names no bundle, the store has none, or the bundle does not hold the
    accepted commit. The workspace must already hold the run's source commit.
    """
    if record.bundle is None or record.accepted_commit is None:
        return False
    with tempfile.TemporaryDirectory(dir=_staging(workspace)) as staging:
        path = Path(staging) / "task.bundle"
        if not bundles.fetch(record.run_id, record.task_id, path):
            return False
        try:
            workspace.import_bundle(path, record.accepted_commit)
        except WorkspaceError:
            return False
    return True


def _staging(workspace: Workspace) -> Path:
    workspace.root.mkdir(parents=True, exist_ok=True)
    return workspace.root

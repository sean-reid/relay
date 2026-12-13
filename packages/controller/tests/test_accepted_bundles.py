"""An accepted task's commit survives the loss of the controller's workspace, on each backend."""

import shutil
import subprocess
from pathlib import Path

import pytest
from slice_support import Clock, scripted, submit_slice_to

from relay_controller.bundling import restore_bundle
from relay_controller.local import carry
from relay_controller.workspace import Workspace
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend, file_backend
from relay_store.bundles import Bundles, S3Bundles, bundle_name
from repo_fixture import Repo


@pytest.fixture(params=["file", "cloud"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "file":
        return file_backend(tmp_path / "store")
    chosen: Backend = request.getfixturevalue("cloud")
    return chosen


def tree(repo: Path, commit: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", commit],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def carry_run(backend: Backend, run_id: str, clock: Clock, bundles: Bundles) -> None:
    carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        scripted(),
        clock,
        evidence=backend.evidence,
        bundles=bundles,
    )


def test_a_rebuilt_workspace_gets_every_accepted_commit_back_from_the_stored_bundles(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    carry_run(backend, run_id, clock, backend.bundles)
    run = backend.records.run(run_id)
    assert run.state is RunState.PUBLISHING
    records = backend.records.tasks(run_id)
    assert {record.bundle for record in records} == {bundle_name(r.task_id) for r in records}
    before = backend.scratch.workspace(run_id) / "repo.git"
    expected = {
        r.task_id: tree(before, r.accepted_commit or "") for r in records if r.accepted_commit
    }
    assert len(expected) == len(records) > 1

    shutil.rmtree(backend.scratch.workspace(run_id))
    rebuilt = Workspace(backend.scratch.workspace(run_id), run.submitted_at)
    source = backend.inputs.input_file(run.input_revision, "source.bundle")
    rebuilt.import_bundle(source, run.source_commit)
    for record in records:
        assert record.accepted_commit is not None
        assert not rebuilt.has_commit(record.accepted_commit)
        assert restore_bundle(rebuilt, backend.bundles, record)
        assert tree(rebuilt.repo, record.accepted_commit) == expected[record.task_id]


def test_a_bundle_that_cannot_be_written_leaves_the_task_accepted_with_none_recorded(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    bundles = backend.bundles
    if isinstance(bundles, S3Bundles):
        bundles = S3Bundles("no-such-bucket", bundles.client)
    else:
        (backend.scratch.run_directory(run_id) / "bundles").write_text("in the way")
    carry_run(backend, run_id, clock, bundles)

    records = backend.records.tasks(run_id)
    assert {record.state for record in records} == {TaskState.ACCEPTED}
    assert {record.bundle for record in records} == {None}
    assert backend.records.run(run_id).state is RunState.PUBLISHING
    assert "so it cannot be carried into a later run" in capsys.readouterr().err

"""An accepted task's commit survives the loss of the controller's workspace, on each backend."""

import shutil
import subprocess
from pathlib import Path

import pytest
from control_support import go, once, task_states
from question_support import Ticking
from slice_support import Clock, Submit, scripted, stop_at, submit_slice_to

from relay_controller.bundling import restore_bundle
from relay_controller.local import carry
from relay_controller.workspace import Workspace
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend, file_backend
from relay_store.bundles import Bundles, FileBundles, S3Bundles, bundle_name
from relay_store.local import LocalStore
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
    assert {record.bundle and record.bundle.name for record in records} == {
        bundle_name(r.task_id) for r in records
    }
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


def corrupt(backend: Backend, run_id: str, task_id: str) -> None:
    if isinstance(backend.bundles, S3Bundles):
        backend.bundles.client.put_object(
            Bucket=backend.bundles.bucket, Key=f"bundles/{run_id}/{task_id}.bundle", Body=b"junk"
        )
    else:
        (backend.scratch.run_directory(run_id) / bundle_name(task_id)).write_bytes(b"junk")


def test_a_bundle_that_is_damaged_or_lacks_the_commit_is_not_restored(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    carry_run(backend, run_id, clock, backend.bundles)
    run = backend.records.run(run_id)
    first, second = backend.records.tasks(run_id)[:2]
    shutil.rmtree(backend.scratch.workspace(run_id))
    rebuilt = Workspace(backend.scratch.workspace(run_id), run.submitted_at)
    rebuilt.import_bundle(
        backend.inputs.input_file(run.input_revision, "source.bundle"), run.source_commit
    )

    wrong = first.model_copy(update={"accepted_commit": "e" * 40})
    assert not restore_bundle(rebuilt, backend.bundles, wrong)
    assert not wrong.accepted_commit or not rebuilt.has_commit(wrong.accepted_commit)

    corrupt(backend, run_id, second.task_id)
    assert not restore_bundle(rebuilt, backend.bundles, second)
    assert second.accepted_commit is not None
    assert not rebuilt.has_commit(second.accepted_commit)
    assert restore_bundle(rebuilt, backend.bundles, first)


def test_a_task_record_without_a_bundle_is_not_restored(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    carry_run(backend, run_id, clock, backend.bundles)
    run = backend.records.run(run_id)
    record = backend.records.tasks(run_id)[0].model_copy(update={"bundle": None})
    rebuilt = Workspace(backend.scratch.workspace(run_id), run.submitted_at)
    assert not restore_bundle(rebuilt, backend.bundles, record)


def test_an_accept_repeated_after_a_stop_keeps_one_good_bundle(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(), Ticking()
    with monkeypatch.context() as patched:
        stop_at(patched, "_accept_task")
        with pytest.raises(KeyboardInterrupt):
            once(store, run_id, clock)
    assert task_states(store, run_id)["api"] is TaskState.VERIFYING

    once(store, run_id, clock)
    (api,) = (task for task in store.tasks(run_id) if task.task_id == "api")
    assert api.state is TaskState.ACCEPTED
    assert api.bundle is not None
    kept = store.scratch.run_directory(run_id) / api.bundle.name
    before = kept.read_bytes()

    go(store, run_id, clock)
    (again,) = (task for task in store.tasks(run_id) if task.task_id == "api")
    assert again.bundle == api.bundle
    assert kept.read_bytes() == before
    assert FileBundles(store.scratch).fetch(run_id, api.bundle, store.root / "check.bundle")

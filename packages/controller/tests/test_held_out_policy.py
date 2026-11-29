from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from held_out_support import HELD_OUT, submit_held_out
from slice_support import scripted

import relay_cli.prepare
from bundle_fixture import seam
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.local import carry
from relay_controller.main import main
from relay_controller.session import ControllerError
from relay_controller.workspace import Workspace
from relay_domain.held_out import held_out_problems as bundle_held_out_problems
from relay_domain.states import RunState
from relay_store.gitio import GitError
from relay_store.local import LocalStore
from repo_fixture import Repo


def test_a_run_with_a_held_out_check_is_refused_unless_it_runs_in_containers(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    before = store.run(run_id)
    with pytest.raises(ControllerError, match="held-out check api-held-out"):
        carry(*seam(store), run_id, scripted(), clock)
    assert store.run(run_id) == before
    assert before.state is RunState.QUEUED
    assert store.tasks(run_id) == ()


def test_the_scripted_controller_runs_a_held_out_check_and_warns_once_on_stderr(
    store: LocalStore, repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_held_out(repo, store, at=datetime.now(UTC))
    status = main(
        ["run", run_id, "--script", str(HELD_OUT / "script.json"), "--store", str(store.root)]
    )
    assert status == 0
    error = capsys.readouterr().err
    assert error.count("not secret under the local runner") == 1
    assert f"run {run_id}: held-out check api-held-out is not secret" in error


def test_a_run_without_held_out_checks_gives_no_warning(
    store: LocalStore,
    submit_slice: Callable[..., str],
    clock: Callable[[], datetime],
    capsys: pytest.CaptureFixture[str],
) -> None:
    carry(*seam(store), submit_slice(), scripted(), clock, scripted=True)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        ("checks/hidden.sh", "// in the source\n", "lands a file at checks/hidden.sh"),
        ("checks", "a file where a directory is wanted\n", "lands checks/hidden.sh under a file"),
        ("checks/hidden.sh/inner", "x\n", "lands a file at checks/hidden.sh"),
    ],
)
def test_a_hand_built_bundle_cannot_put_a_held_out_file_in_the_workers_tree(
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    content: str,
    expected: str,
) -> None:
    repo.write(path, content)
    repo.git("add", "--", path)
    repo.git("commit", "--quiet", "--message", f"add {path}")
    monkeypatch.setattr(relay_cli.prepare, "held_out_problems", _bundle_only)
    run_id = submit_held_out(repo, store)
    run = carry(*seam(store), run_id, scripted(), clock, scripted=True)
    assert run.state is RunState.FAILED
    assert expected in store.events(run_id)[-1].rationale
    assert store.attempts(run_id, "api") == ()


def test_a_container_runner_with_a_worker_that_is_not_sandboxed_is_refused(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    runner = ContainerRunner(DockerSandbox("image"))
    with pytest.raises(ControllerError, match="held-out check api-held-out"):
        carry(*seam(store), run_id, scripted(), clock, runner)
    assert store.run(run_id).state is RunState.QUEUED


def test_a_run_without_held_out_files_never_lists_the_source_tree(
    store: LocalStore,
    submit_slice: Callable[..., str],
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(self: Workspace, commit: str) -> tuple[str, ...]:
        raise AssertionError("the source tree was listed")

    monkeypatch.setattr(Workspace, "paths", refuse)
    run = carry(*seam(store), submit_slice(), scripted(), clock)
    assert run.state is RunState.PUBLISHING


def test_a_git_failure_listing_the_source_tree_fails_the_run_with_a_rationale(
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: Workspace, commit: str) -> tuple[str, ...]:
        raise GitError("ls-tree failed")

    monkeypatch.setattr(Workspace, "paths", broken)
    run_id = submit_held_out(repo, store)
    run = carry(*seam(store), run_id, scripted(), clock, scripted=True)
    assert run.state is RunState.FAILED
    rationale = store.events(run_id)[-1].rationale
    assert rationale == "git could not list the source tree for held-out files: ls-tree failed"
    assert store.attempts(run_id, "api") == ()


def _bundle_only(directory: Any, repo: Any, captured: Any, *rest: Any) -> list[str]:
    return bundle_held_out_problems(*rest)

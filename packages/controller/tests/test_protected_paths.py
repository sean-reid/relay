import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from slice_support import Clock, Submit, planting, scripted, states

import relay_controller.verify
from bundle_fixture import built, seam
from relay_controller.local import carry
from relay_controller.workspace import Workspace
from relay_domain.identifiers import may_write
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.gitio import GitError
from relay_store.local import LocalStore
from relay_store.report import render
from repo_fixture import Repo


def protecting(check: int, *globs: str) -> Callable[[dict[str, Any]], None]:
    def alter(checks: dict[str, Any]) -> None:
        checks["checks"][check]["protected_paths"] = list(globs)

    return alter


def edit_api(tree: Path) -> None:
    (tree / "src" / "api.txt").write_text("reach, edited\n")


def add_under_src(tree: Path) -> None:
    (tree / "src" / "new").mkdir()
    (tree / "src" / "new" / "extra.txt").write_text("reach\n")


def delete_api(tree: Path) -> None:
    (tree / "src" / "api.txt").unlink()


@pytest.mark.parametrize(
    ("plant", "globs", "path"),
    [
        (edit_api, ("src/api.txt",), "src/api.txt"),
        (add_under_src, ("src/new/**",), "src/new/extra.txt"),
        (delete_api, ("src/*.txt",), "src/api.txt"),
    ],
)
def test_a_candidate_touching_a_protected_path_is_refused(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    plant: Callable[[Path], None],
    globs: tuple[str, ...],
    path: str,
) -> None:
    run_id = submit_slice(acceptance=protecting(0, *globs))
    run = carry(*seam(store)[:3], run_id, planting(api=plant), clock)
    assert run.state is RunState.INCOMPLETE
    assert states(store, run_id)["api"] is TaskState.FAILED
    first, *_ = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == f"{path} is protected by check api-has-reach"
    assert first.checks == ()


def test_a_candidate_that_leaves_the_protected_paths_alone_passes(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(acceptance=protecting(0, "README.md", "tests/**"))
    run = carry(*seam(store)[:3], run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}


def refused(store: LocalStore, run_id: str, task: str = "api") -> str:
    first, *_ = store.attempts(run_id, task)
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks == ()
    return first.detail


def rename_out_and_in(tree: Path) -> None:
    (tree / "src" / "in").mkdir()
    (tree / "src" / "api.txt").rename(tree / "src" / "in" / "api.txt")


def make_it_executable(tree: Path) -> None:
    (tree / "src" / "api.txt").chmod(0o755)


def add_a_case_variant(tree: Path) -> None:
    (tree / "src" / "Extra.TXT").write_text("reach\n")


def replace_the_directory_with_a_file(tree: Path) -> None:
    shutil.rmtree(tree / "src" / "pinned")
    (tree / "src" / "pinned").write_text("reach\n")


def test_a_rename_is_refused_on_both_sides(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(acceptance=protecting(0, "src/api.txt", "src/in/**"))
    carry(*seam(store)[:3], run_id, planting(api=rename_out_and_in), clock)
    assert refused(store, run_id) == (
        "src/api.txt is protected by check api-has-reach; "
        "src/in/api.txt is protected by check api-has-reach"
    )


@pytest.mark.parametrize(
    ("plant", "globs", "path"),
    [
        (make_it_executable, ("src/api.txt",), "src/api.txt"),
        (edit_api, ("SRC/API.TXT",), "src/api.txt"),
        (add_a_case_variant, ("src/extra.txt",), "src/Extra.TXT"),
    ],
)
def test_a_mode_change_or_a_case_variant_does_not_slip_past(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    plant: Callable[[Path], None],
    globs: tuple[str, ...],
    path: str,
) -> None:
    run_id = submit_slice(acceptance=protecting(0, *globs))
    carry(*seam(store)[:3], run_id, planting(api=plant), clock)
    assert refused(store, run_id) == f"{path} is protected by check api-has-reach"


def test_a_protected_directory_replaced_by_a_file_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, repo: Repo
) -> None:
    repo.write("src/pinned/x.txt", "pinned\n")
    repo.commit("add a pinned directory")
    run_id = submit_slice(acceptance=protecting(0, "src/pinned/**"))
    carry(*seam(store)[:3], run_id, planting(api=replace_the_directory_with_a_file), clock)
    assert refused(store, run_id) == "src/pinned/x.txt is protected by check api-has-reach"


def test_a_path_that_is_writable_and_protected_is_refused_for_the_task(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    assert may_write(("src/**",), "src/api.txt")
    run_id = submit_slice(acceptance=protecting(0, "src/api.txt"))
    carry(*seam(store)[:3], run_id, planting(api=edit_api), clock)
    assert refused(store, run_id) == "src/api.txt is protected by check api-has-reach"


def test_a_path_only_another_tasks_check_protects_is_refused_at_the_edit(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(acceptance=protecting(1, "src/api.txt"))
    run = carry(*seam(store)[:3], run_id, planting(api=edit_api), clock)
    assert run.state is RunState.INCOMPLETE
    assert refused(store, run_id) == "src/api.txt is protected by check cli-present"
    assert len(store.attempts(run_id, "api")) == 2
    assert states(store, run_id)["cli"] is TaskState.ACCEPTED


def skip_the_task_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay_controller.verify, "protected_problems", lambda paths, checks: [])


def test_the_combined_check_refuses_a_branch_that_changed_a_protected_path(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_the_task_rule(monkeypatch)
    run_id = submit_slice(acceptance=protecting(1, "src/**"))
    run = carry(*seam(store)[:3], run_id, scripted(), clock)
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    assert run.state is RunState.FAILED
    message = (
        "the combined candidate changed protected paths: "
        "src/api.txt is protected by check cli-present"
    )
    assert store.events(run_id)[-1].rationale == message
    assert message in render(built(store, run_id))
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.checks == ()


def test_a_git_failure_in_the_combined_check_fails_the_run(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Workspace, base: str, commit: str) -> tuple[str, ...]:
        raise GitError("no such object")

    monkeypatch.setattr(Workspace, "changed_paths", broken)
    run_id = submit_slice(acceptance=protecting(1, "README.md"))
    run = carry(*seam(store)[:3], run_id, scripted(), clock)
    assert run.state is RunState.FAILED
    assert store.events(run_id)[-1].rationale == (
        "git could not process the combined candidate: no such object"
    )

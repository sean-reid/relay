from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from slice_support import Clock, Submit, planting, scripted, states

from relay_controller.local import carry
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore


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
    run = carry(store, run_id, planting(api=plant), clock)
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
    run = carry(store, run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}


def test_the_combined_check_refuses_a_branch_that_changed_a_protected_path(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(acceptance=protecting(1, "src/**"))
    run = carry(store, run_id, scripted(), clock)
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    assert run.state is RunState.FAILED
    rationale = store.events(run_id)[-1].rationale
    assert rationale == (
        "the combined candidate changed protected paths: "
        "src/api.txt is protected by check cli-present"
    )
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.checks == ()

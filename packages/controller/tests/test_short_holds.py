"""Holds for a short disk that no task accounts for are counted apart, and too many in a row
stop for the owner in every step that can be held."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from host_cut_support import Cut, Shell, plain
from kept_support import Scene, scene
from slice_support import (
    GOOD,
    PLANNED,
    SPLIT,
    Clock,
    Metered,
    altered,
    states,
    submit_slice_to,
)

from bundle_fixture import file_evidence, seam
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import (
    DISK_SHORT_ATTEMPT,
    MAX_DISK_HOLDS,
    MAX_SHORT_HOLDS,
    DiskFullError,
    unattributed,
)
from relay_controller.deps_types import DependencyOutageError
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.scratch_watch import DiskShortError
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment, AttemptHeldError
from relay_domain.questions import CANCEL_RUN
from relay_domain.results import ResultStatus
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

SCRIPT = altered(api=(GOOD.tasks["api"][0],) * (MAX_SHORT_HOLDS + 3))
ENDLESS = MAX_SHORT_HOLDS + 5
DIFF = (
    "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n"
    "+reach(start) lists every state reachable from start\n"
)
TOO_BIG = Step(status=ResultStatus.FAILED, summary="too big for one attempt", too_big=True)


def a_change(manifest: dict[str, Any]) -> None:
    manifest["schema_version"] = "1.5"
    manifest["tasks"][0]["change"] = True
    manifest["tasks"][0]["acceptance_checks"] = ["api-has-reach", "api-snapshot"]


def with_snapshot(checks: dict[str, Any]) -> None:
    checks["schema_version"] = "1.2"
    checks["checks"].append(
        {
            "id": "api-snapshot",
            "adapter": "snapshot",
            "version": 1,
            "environment": "shell@project",
            "argv": ["cat", "src/api.txt"],
            "timeout_seconds": 30,
            "expected_diff": "table.diff",
            "protected_paths": ["table.diff"],
        }
    )


class Endless(BaseException):
    """The step was held more often than any bound allows."""


def held(calls: list[str]) -> None:
    calls.append("held")
    if len(calls) > ENDLESS:
        raise Endless
    raise AttemptHeldError(DISK_SHORT_ATTEMPT)


def short() -> DiskShortError:
    return DiskShortError("no space left on device", unattributed=True)


class Short(Shell):
    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        raise short()


def questions(run: Scene) -> list[str]:
    return [q.text for q in run.store.questions(run.run_id) if q.pending]


def test_a_task_whose_attempts_are_always_held_is_blocked_with_a_question(tmp_path: Path) -> None:
    calls: list[str] = []

    class Held(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            held(calls)

    run = scene(tmp_path, retries=0)
    done = run.carry(SCRIPT, Held)
    assert len(calls) == MAX_SHORT_HOLDS
    task = run.task()
    assert (task.state, task.short_holds, task.infrastructure_retries) == (TaskState.BLOCKED, 0, 0)
    assert done.state is RunState.NEEDS_INPUT
    (asked,) = questions(run)
    assert f"the disk ran short {MAX_SHORT_HOLDS} times in a row" in asked


def test_a_task_whose_checks_are_always_held_is_blocked_with_a_question(tmp_path: Path) -> None:
    run = scene(tmp_path, retries=0)
    runner = ContainerRunner(Sandboxes(Short(Cut(), False)))
    held_rounds = 0
    for _ in range(ENDLESS):
        run.clock.wait(timedelta(hours=1))
        try:
            run.carry(SCRIPT, plain(Cut()), runner=runner, enduring=True)
        except DiskFullError:
            held_rounds += 1
            assert run.task().short_holds == held_rounds
            assert run.task().disk_holds == 0
        else:
            break
    assert held_rounds == MAX_SHORT_HOLDS - 1
    assert held_rounds > MAX_DISK_HOLDS
    assert run.task().state is TaskState.BLOCKED
    assert "the disk ran short" in questions(run)[0]


def test_a_review_that_is_always_held_blocks_the_task(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    repo.write("table.diff", DIFF)
    repo.commit("add the expected diff")
    run_id = submit_slice_to(repo, store, store, a_change, with_snapshot)
    calls: list[str] = []

    class Held(Metered):
        def review(self, assignment: Assignment) -> Any:
            held(calls)

    carry(*seam(store), run_id, lambda w: Held(file_evidence(store), GOOD, w), clock)
    assert len(calls) == MAX_SHORT_HOLDS
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert any("the disk ran short" in q.text for q in store.questions(run_id) if q.pending)


def test_a_planning_step_that_is_always_held_blocks_the_task(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, store, store, fixture=SPLIT)
    calls: list[str] = []
    script = PLANNED.model_copy(update={"tasks": {**PLANNED.tasks, "api": (TOO_BIG,)}})

    class Held(Metered):
        def plan(self, assignment: Assignment) -> Any:
            held(calls)

    for _ in range(ENDLESS):
        carry(*seam(store), run_id, lambda w: Held(file_evidence(store), script, w), clock)
        if states(store, run_id)["api"] is not TaskState.SPLITTING:
            break
    assert len(calls) == MAX_SHORT_HOLDS
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    held_attempts = [a for a in store.attempts(run_id, "api") if a.state is AttemptState.CANCELLED]
    assert len(held_attempts) == MAX_SHORT_HOLDS


class Combined:
    """Passes every task's checks and cannot run the combined one for a short disk."""

    isolated = False

    def __init__(self) -> None:
        self.inner = ContainerRunner(Sandboxes(Shell(Cut(), False)))

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if log.parent.name == "combined":
            raise DiskFullError("the disk is full") from short()
        return self.inner.execute(definition, tree, log)


def test_a_combined_check_that_is_always_held_asks_the_owner(tmp_path: Path) -> None:
    run = scene(tmp_path, retries=0)
    done = None
    held_rounds = 0
    for _ in range(ENDLESS):
        run.clock.wait(timedelta(hours=1))
        try:
            done = run.carry(SCRIPT, plain(Cut()), runner=Combined(), enduring=True)
        except DiskFullError:
            held_rounds += 1
        else:
            break
    assert held_rounds == MAX_SHORT_HOLDS - 1
    assert done is not None
    assert done.state is RunState.NEEDS_INPUT
    (question,) = [q for q in run.store.questions(run.run_id) if q.pending]
    assert "The combined check could not finish" in question.text
    assert CANCEL_RUN in question.choices
    again = run.carry(SCRIPT, plain(Cut()), runner=Combined(), enduring=True)
    assert again.state is RunState.NEEDS_INPUT
    candidate = run.store.candidate(run.run_id)
    assert candidate is not None
    assert candidate.short_holds == MAX_SHORT_HOLDS


def test_dependencies_stopped_for_a_short_disk_hold_the_run_and_are_no_outage(
    tmp_path: Path,
) -> None:
    def prepare(source: Any, environments: Any) -> Any:
        raise DependencyOutageError("the fetch was stopped") from short()

    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError) as caught:
        run.carry(SCRIPT, plain(Cut()), dependencies=prepare, enduring=True)
    assert unattributed(caught.value)

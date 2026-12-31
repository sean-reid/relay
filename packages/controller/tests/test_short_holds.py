"""Holds for a short disk that no task accounts for are counted apart, and too many in a row
stop for the owner in every step that can be held."""

import contextlib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from host_cut_support import Cut, Shell, plain
from kept_support import Scene, scene
from slice_support import (
    GOOD,
    OWNER,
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
from relay_domain.questions import CANCEL_RUN, STOP, TRY_AGAIN
from relay_domain.results import ResultStatus
from relay_domain.review import ReviewVerdict
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

SCRIPT = altered(api=(GOOD.tasks["api"][0],) * (MAX_SHORT_HOLDS + 3))
ENDLESS = MAX_SHORT_HOLDS + 5
DIFF = (
    "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n"
    "+reach(start) lists every state reachable from start\n"
)
APPROVE = ReviewVerdict(verdict="approve")
REJECT = ReviewVerdict.model_validate(
    {
        "verdict": "reject",
        "findings": [{"file": "src/api.txt", "line": 1, "problem": "It does not say what."}],
    }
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


class Enough(BaseException):
    """The script of holds and verdicts is over; the record is read as it stands."""


WRONG = Step(write={"src/api.txt": "nothing here\n"}, summary="a note without the word")


def test_a_verdict_on_an_attempt_ends_the_row_of_holds(tmp_path: Path) -> None:
    turns = ["held", "held", "work", "held", "stop"]

    class Turns(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            turn = turns.pop(0)
            if turn == "held":
                raise AttemptHeldError(DISK_SHORT_ATTEMPT)
            if turn == "stop":
                raise Enough
            return super().work(assignment)

    run = scene(tmp_path, limit=5)
    with pytest.raises(Enough):
        run.carry(altered(api=(WRONG,) * 8), Turns)
    assert run.task().semantic_attempts == 1
    assert run.task().short_holds == 1


class Flaky(Shell):
    """A check sandbox that goes through `turns`: a short disk, or a check that fails."""

    def __init__(self, turns: list[str]) -> None:
        super().__init__(Cut(), False)
        self.turns = turns

    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        if self.turns.pop(0) == "short":
            raise short()
        named["log"].write_bytes(b"")
        return Finished(1)


def test_a_verdict_on_the_checks_ends_the_row_of_holds(tmp_path: Path) -> None:
    run = scene(tmp_path, limit=5)
    runner = ContainerRunner(Sandboxes(Flaky(["short", "short", "fail", "short"])))
    for _ in range(3):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError):
            run.carry(SCRIPT, plain(Cut()), runner=runner, enduring=True)
    assert run.task().semantic_attempts == 1
    assert run.task().short_holds == 1


def reviewed(repo: Repo, store: LocalStore, clock: Clock, turns: list[str]) -> Any:
    """Carry a change task whose reviews go through `turns` until they run out, and return the
    task's record."""
    repo.write("table.diff", DIFF)
    repo.commit("add the expected diff")

    def patient(manifest: dict[str, Any]) -> None:
        a_change(manifest)
        manifest["execution"]["max_semantic_attempts_per_task"] = 5

    run_id = submit_slice_to(repo, store, store, patient, with_snapshot)

    class Turns(Metered):
        def review(self, assignment: Assignment) -> Any:
            if not turns:
                raise Enough
            turn = turns.pop(0)
            if turn == "held":
                raise AttemptHeldError(DISK_SHORT_ATTEMPT)
            if turn == "crash":
                raise RuntimeError("the reviewer broke")
            return APPROVE if turn == "approve" else REJECT

    script = altered(api=(GOOD.tasks["api"][0],) * 30)
    with contextlib.suppress(Enough):
        carry(*seam(store), run_id, lambda w: Turns(file_evidence(store), script, w), clock)
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    return task


def test_an_approval_ends_the_row_of_holds(repo: Repo, store: LocalStore, clock: Clock) -> None:
    task = reviewed(repo, store, clock, ["held", "held", "approve"])
    assert (task.state, task.short_holds) == (TaskState.ACCEPTED, 0)


def test_a_rejection_ends_the_row_of_holds(repo: Repo, store: LocalStore, clock: Clock) -> None:
    task = reviewed(repo, store, clock, ["held", "held", "reject", "held"])
    assert task.short_holds == 1


def test_the_rejection_that_blocks_the_task_ends_the_row_of_holds(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    task = reviewed(repo, store, clock, ["reject", "reject", "held", "held", "reject"])
    assert (task.state, task.short_holds) == (TaskState.BLOCKED, 0)


def test_a_review_that_ends_with_no_verdict_keeps_the_row_of_holds(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    task = reviewed(repo, store, clock, ["held", "held", "crash", "held"])
    assert task.short_holds == 3


class Then:
    """The combined check is held `holds` times, then runs."""

    isolated = False

    def __init__(self, holds: int) -> None:
        self.holds = holds
        self.inner = ContainerRunner(Sandboxes(Shell(Cut(), False)))

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if log.parent.name == "combined" and self.holds:
            self.holds -= 1
            raise DiskFullError("the disk is full") from short()
        return self.inner.execute(definition, tree, log)


def carried(run: Scene, runner: Then, rounds: int, worker: Any = None) -> Any:
    done = None
    for _ in range(rounds):
        run.clock.wait(timedelta(hours=1))
        with contextlib.suppress(DiskFullError):
            done = run.carry(SCRIPT, worker or plain(Cut()), runner=runner, enduring=True)
    return done


def answered(run: Scene, text: str) -> None:
    (question,) = [q for q in run.store.questions(run.run_id) if q.pending]
    run.store.answer_question(question, text, OWNER, run.clock())


def combined_holds(run: Scene) -> int:
    candidate = run.store.candidate(run.run_id)
    assert candidate is not None
    return candidate.short_holds


def test_a_verdict_on_the_combined_check_ends_the_row_of_holds(tmp_path: Path) -> None:
    run = scene(tmp_path)
    done = carried(run, Then(2), 3)
    assert done.state is RunState.PUBLISHING
    assert combined_holds(run) == 0


def test_an_integration_ends_the_combined_row_of_holds(tmp_path: Path) -> None:
    run = scene(tmp_path)

    class Marking(ScriptedWorker):
        """Leaves a count on the candidate, as an earlier row of holds would have."""

        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            candidate = run.store.candidate(run.run_id)
            assert candidate is not None
            run.store.save_candidate(candidate.model_copy(update={"short_holds": 3}))
            return super().work(assignment)

    carried(run, Then(1), 1, Marking)
    assert combined_holds(run) == 1


def test_trying_the_combined_check_again_starts_a_new_row(tmp_path: Path) -> None:
    run = scene(tmp_path)
    runner = Then(MAX_SHORT_HOLDS + 1)
    carried(run, runner, MAX_SHORT_HOLDS)
    answered(run, TRY_AGAIN)
    carried(run, runner, 1)
    assert combined_holds(run) == 1
    assert not [q for q in run.store.questions(run.run_id) if q.pending]
    assert carried(run, runner, 1).state is RunState.PUBLISHING


def test_cancelling_at_the_combined_question_cancels_the_run(tmp_path: Path) -> None:
    run = scene(tmp_path)
    runner = Then(MAX_SHORT_HOLDS)
    carried(run, runner, MAX_SHORT_HOLDS)
    answered(run, CANCEL_RUN)
    assert carried(run, runner, 1).state is RunState.CANCELLED


def blocked(tmp_path: Path) -> tuple[Scene, list[str], Any]:
    """A task blocked by a full row of holds, and a worker that does what the next of `turns`
    says, working once they run out."""
    turns = ["held"] * MAX_SHORT_HOLDS

    class Turns(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            turn = turns.pop(0) if turns else "work"
            if turn == "held":
                raise AttemptHeldError(DISK_SHORT_ATTEMPT)
            if turn == "stop":
                raise Enough
            return super().work(assignment)

    run = scene(tmp_path)
    run.carry(SCRIPT, Turns)
    assert run.task().state is TaskState.BLOCKED
    return run, turns, Turns


def test_trying_a_blocked_task_again_starts_a_new_row(tmp_path: Path) -> None:
    run, turns, worker = blocked(tmp_path)
    answered(run, TRY_AGAIN)
    turns += ["held", "stop"]
    with pytest.raises(Enough):
        run.carry(SCRIPT, worker)
    assert run.task().short_holds == 1
    assert not [q for q in run.store.questions(run.run_id) if q.pending]


def test_stopping_a_blocked_task_fails_it(tmp_path: Path) -> None:
    run, _, worker = blocked(tmp_path)
    answered(run, STOP)
    run.carry(SCRIPT, worker)
    assert run.task().state is TaskState.FAILED

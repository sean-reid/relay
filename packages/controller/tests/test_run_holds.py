"""Short-disk holds of the combined check, planning, the Lean warm step and the dependency
install: each is counted for the run, too many in a row ask the owner once, and a step that runs
through starts the count again."""

import contextlib
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from hold_support import SCRIPT, TOO_BIG, Enough, Then, answered, installing, short
from host_cut_support import Cut, Shell, plain
from kept_support import GAVE_UP, RIGHT, SCOPES, Scene, finishing, scene
from lean_reuse_support import Lean, carried, submitted
from slice_support import OWNER, PLANNED, SPLIT, Clock, Metered, altered, submit_slice_to

from bundle_fixture import file_evidence, seam
from relay_controller import local
from relay_controller.candidate_scan import CandidateScan
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import (
    DISK_FULL_ATTEMPT,
    DISK_SHORT_ATTEMPT,
    MAX_DISK_HOLDS,
    MAX_SHORT_HOLDS,
    DiskFullError,
)
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.questions import heal
from relay_controller.scripted import ScriptedWorker
from relay_controller.worker import Assignment, AttemptHeldError
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import CANCEL_RUN, TRY_AGAIN, Question
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import CandidateRecord
from relay_domain.workability import resumable_in, unasked_blocked
from relay_store.gitio import GitError
from relay_store.local import LocalStore
from repo_fixture import Repo

KINDS = [(False, MAX_DISK_HOLDS), (True, MAX_SHORT_HOLDS)]


def pending(store: LocalStore, run_id: str) -> list[Question]:
    return [q for q in store.questions(run_id) if q.pending]


def candidate(store: LocalStore, run_id: str) -> CandidateRecord:
    found = store.candidate(run_id)
    assert found is not None
    return found


class Blamed(Then):
    """The combined check is held `holds` times for a disk it filled, then runs."""

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if log.parent.name == "combined" and self.holds:
            self.holds -= 1
            raise DiskFullError("the disk is full") from short(False)
        return self.inner.execute(definition, tree, log)


def rounds(run: Scene, count: int, **options: Any) -> Any:
    done = None
    for _ in range(count):
        run.clock.wait(timedelta(hours=1))
        with contextlib.suppress(DiskFullError):
            done = run.carry(SCRIPT, plain(Cut()), enduring=True, **options)
    return done


def test_a_combined_check_that_keeps_filling_the_disk_asks_once(tmp_path: Path) -> None:
    run = scene(tmp_path)
    runner = Blamed(100)
    assert rounds(run, MAX_DISK_HOLDS, runner=runner).state is RunState.NEEDS_INPUT
    assert rounds(run, 2, runner=runner).state is RunState.NEEDS_INPUT
    assert runner.holds == 100 - MAX_DISK_HOLDS
    (question,) = pending(run.store, run.run_id)
    assert f"the disk ran short {MAX_DISK_HOLDS} times in a row" in question.text
    assert "The combined check could not finish" in question.text


def test_a_verdict_on_the_combined_check_ends_the_row_of_blamed_holds(tmp_path: Path) -> None:
    run = scene(tmp_path)
    done = rounds(run, MAX_DISK_HOLDS, runner=Blamed(MAX_DISK_HOLDS - 1))
    assert done.state is RunState.PUBLISHING
    assert candidate(run.store, run.run_id).disk_holds == 0


def planning(
    repo: Repo, store: LocalStore, clock: Clock, turns: list[str], calls: list[str]
) -> tuple[str, Callable[[], Any]]:
    """A task too big for one attempt, whose planning attempts are held as `turns` say."""
    run_id = submit_slice_to(repo, store, store, fixture=SPLIT)
    script = PLANNED.model_copy(update={"tasks": {**PLANNED.tasks, "api": (TOO_BIG,) * 3}})

    class Held(Metered):
        def plan(self, assignment: Assignment) -> Any:
            if not turns:
                raise Enough
            calls.append(turns[0])
            raise AttemptHeldError(turns.pop(0))

    def once() -> Any:
        with contextlib.suppress(Enough):
            return carry(
                *seam(store), run_id, lambda w: Held(file_evidence(store), script, w), clock
            )

    return run_id, once


def api(store: LocalStore, run_id: str) -> TaskState:
    return next(task.state for task in store.tasks(run_id) if task.task_id == "api")


def test_planning_that_keeps_filling_the_disk_asks_once_and_plans_no_more(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    calls: list[str] = []
    turns = [DISK_FULL_ATTEMPT] * (MAX_DISK_HOLDS + 3)
    run_id, once = planning(repo, store, clock, turns, calls)
    for _ in range(MAX_DISK_HOLDS + 3):
        once()
    assert len(calls) == MAX_DISK_HOLDS
    assert api(store, run_id) is TaskState.BLOCKED
    (question,) = pending(store, run_id)
    assert f"the disk ran short {MAX_DISK_HOLDS} times in a row" in question.text


def test_a_hold_for_another_reason_does_not_end_the_row_of_planning_holds(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    calls: list[str] = []
    turns = [DISK_FULL_ATTEMPT, DISK_FULL_ATTEMPT, "the month is closed", DISK_FULL_ATTEMPT]
    run_id, once = planning(repo, store, clock, turns, calls)
    for _ in range(4):
        once()
    assert api(store, run_id) is TaskState.BLOCKED


def test_trying_a_task_held_in_planning_again_starts_a_new_row(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    calls: list[str] = []
    turns = [DISK_FULL_ATTEMPT] * (MAX_DISK_HOLDS + 1)
    run_id, once = planning(repo, store, clock, turns, calls)
    for _ in range(MAX_DISK_HOLDS):
        once()
    (question,) = pending(store, run_id)
    store.answer_question(question, TRY_AGAIN, OWNER, clock())
    once()
    assert len(calls) == MAX_DISK_HOLDS + 1
    assert api(store, run_id) is TaskState.SPLITTING
    assert not pending(store, run_id)


@pytest.mark.parametrize(("nobody", "limit"), KINDS)
def test_an_install_that_keeps_running_short_asks_once_and_fetches_no_more(
    tmp_path: Path, nobody: bool, limit: int
) -> None:
    calls: list[bool | None] = []
    run = scene(tmp_path)
    prepare = installing([nobody] * (limit + 3), calls)
    assert rounds(run, limit + 3, dependencies=prepare).state is RunState.NEEDS_INPUT
    assert len(calls) == limit
    assert not run.attempts()
    (question,) = pending(run.store, run.run_id)
    assert "The dependencies could not be installed" in question.text
    assert f"the disk ran short {limit} times in a row" in question.text


def test_an_install_that_works_ends_its_row_of_holds(tmp_path: Path) -> None:
    run = scene(tmp_path)
    prepare = installing([False, False, None], [])
    assert rounds(run, 3, dependencies=prepare).state is RunState.PUBLISHING
    assert candidate(run.store, run.run_id).install_disk_holds == 0


def test_trying_again_after_an_install_question_starts_a_new_row(tmp_path: Path) -> None:
    run = scene(tmp_path)
    prepare = installing([False] * (MAX_DISK_HOLDS + 1), [])
    rounds(run, MAX_DISK_HOLDS, dependencies=prepare)
    answered(run, TRY_AGAIN)
    rounds(run, 1, dependencies=prepare)
    assert candidate(run.store, run.run_id).install_disk_holds == 1
    assert not pending(run.store, run.run_id)


def test_cancelling_at_an_install_question_cancels_the_run_and_its_tasks(tmp_path: Path) -> None:
    run = scene(tmp_path)
    prepare = installing([False] * MAX_DISK_HOLDS, [])
    rounds(run, MAX_DISK_HOLDS, dependencies=prepare)
    answered(run, CANCEL_RUN)
    assert rounds(run, 1, dependencies=prepare).state is RunState.CANCELLED
    assert run.task().state is TaskState.CANCELLED


def test_cancelling_an_install_question_asked_past_the_deadline_cancels_the_run(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    held = installing([False] * MAX_DISK_HOLDS, [])

    def slow(source: Any, environments: Any) -> Any:
        run.clock.wait(timedelta(days=60))
        return held(source, environments)

    rounds(run, 1, dependencies=held)
    rounds(run, 1, dependencies=held)
    assert rounds(run, 1, dependencies=slow).state is RunState.NEEDS_INPUT
    answered(run, CANCEL_RUN)
    assert rounds(run, 1, dependencies=held).state is RunState.CANCELLED


class Crashed(BaseException):
    """The controller stopped with an attempt open."""


def test_cancelling_at_an_install_question_ends_the_attempt_a_crash_left_open(
    tmp_path: Path,
) -> None:
    class Dies(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            raise Crashed

    run = scene(tmp_path)
    with pytest.raises(Crashed):
        run.carry(SCRIPT, Dies)
    assert [a.state for a in run.attempts()] == [AttemptState.RUNNING]
    prepare = installing([False] * MAX_DISK_HOLDS, [])
    rounds(run, MAX_DISK_HOLDS, dependencies=prepare)
    answered(run, CANCEL_RUN)
    assert rounds(run, 1, dependencies=prepare).state is RunState.CANCELLED
    assert [a.state for a in run.attempts()] == [AttemptState.CANCELLED]


class Warming(Lean):
    """The Lean sandbox whose warm containers are stopped for a short disk as `turns` say."""

    def __init__(self, turns: list[bool]) -> None:
        super().__init__()
        self.turns = turns

    def run_finished(self, argv: Any, tree: Path, **kwargs: Any) -> Any:
        if argv[3] == "warm" and self.turns:
            self.warms += 1
            raise short(self.turns.pop(0))
        return super().run_finished(argv, tree, **kwargs)


def warming(store: LocalStore, run_id: str, clock: Clock, lean: Lean, count: int) -> Any:
    done = None
    for _ in range(count):
        with contextlib.suppress(DiskFullError):
            done = carried(store, run_id, clock, lean, enduring=True)
    return done


@pytest.mark.parametrize(("nobody", "limit"), KINDS)
def test_a_warm_step_that_keeps_running_short_asks_once_and_warms_no_more(
    tmp_path: Path, repo: Repo, store: LocalStore, clock: Clock, nobody: bool, limit: int
) -> None:
    run_id = submitted(tmp_path, repo, store)
    lean = Warming([nobody] * (limit + 3))
    assert warming(store, run_id, clock, lean, limit + 3).state is RunState.NEEDS_INPUT
    assert lean.warms == limit
    assert not store.attempts(run_id, "one")
    (question,) = pending(store, run_id)
    assert "The Lean modules could not be compiled" in question.text
    assert f"the disk ran short {limit} times in a row" in question.text


def test_a_warm_step_that_runs_through_ends_its_row_of_holds(
    tmp_path: Path, repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submitted(tmp_path, repo, store)
    lean = Warming([False] * (MAX_DISK_HOLDS - 1))
    assert warming(store, run_id, clock, lean, MAX_DISK_HOLDS).state is RunState.PUBLISHING
    assert candidate(store, run_id).warm_disk_holds == 0


def held_then(last: Callable[[ScriptedWorker, Assignment], Any]) -> Any:
    """A worker held once for a full disk and once for a short one, then `last`, then no more."""
    turns = [DISK_FULL_ATTEMPT, DISK_SHORT_ATTEMPT, "last"]

    class Turns(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Assignment) -> Any:
            if not turns:
                raise Enough
            turn = turns.pop(0)
            if turn != "last":
                raise AttemptHeldError(turn)
            return last(self, assignment)

    return Turns


def test_a_spent_budget_ends_the_rows_of_holds(tmp_path: Path) -> None:
    def spent(worker: ScriptedWorker, assignment: Assignment) -> Any:
        result = ScriptedWorker.work(worker, assignment)
        return result.model_copy(update={"budget_spent": True})

    run = scene(tmp_path, escalation=False)
    run.carry(altered(api=(GAVE_UP,) * 4), held_then(spent))
    task = run.task()
    assert (task.state, task.disk_holds, task.short_holds) == (TaskState.FAILED, 0, 0)


def test_a_change_git_cannot_process_ends_the_rows_of_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **named: Any) -> Any:
        raise GitError("git could not read the change")

    monkeypatch.setattr(local, "verify", broken)
    run = scene(tmp_path, limit=5)
    with pytest.raises(Enough):
        run.carry(altered(api=(RIGHT,) * 4), held_then(ScriptedWorker.work))
    task = run.task()
    assert (task.semantic_attempts, task.disk_holds, task.short_holds) == (1, 0, 0)


class Short(Shell):
    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        raise short()


def test_a_question_about_the_run_takes_no_id_of_a_question_about_its_task(tmp_path: Path) -> None:
    run = scene(tmp_path)
    script, worker = altered(api=(RIGHT,)), finishing(SCOPES["task"])
    with pytest.raises(DiskFullError):
        run.carry(script, worker, runner=ContainerRunner(Sandboxes(Short(Cut(), False))))
    assert (run.task().attempts, run.task().state) == (1, TaskState.READY)
    held = installing([False] * MAX_DISK_HOLDS, [])
    rounds(run, MAX_DISK_HOLDS, dependencies=held)
    answered(run, TRY_AGAIN)
    absent = CandidateScan((str(tmp_path / "absent"),))
    done = run.carry(script, worker, dependencies=held, candidate_scan=absent)
    assert done.state is RunState.NEEDS_INPUT
    assert run.task().state is TaskState.BLOCKED
    about, blocked = run.store.questions(run.run_id)
    assert (about.question_id, blocked.question_id) == ("api-1-01", "api-1-1")
    assert blocked.pending


def test_a_question_saved_but_never_stored_is_asked_once_under_the_saved_id(tmp_path: Path) -> None:
    run = scene(tmp_path)
    held = installing([False], [])
    rounds(run, 1, dependencies=held)
    unstored = candidate(run.store, run.run_id).model_copy(
        update={"install_disk_holds": MAX_DISK_HOLDS, "cut_question": "api-0-1"}
    )
    run.store.save_candidate(unstored)
    rounds(run, 2, dependencies=held)
    (question,) = run.store.questions(run.run_id)
    assert candidate(run.store, run.run_id).cut_question == question.question_id


def blocked_beside_a_run_question(tmp_path: Path) -> Scene:
    """A blocked task with no question of its own and an answered one about the run."""
    run = scene(tmp_path)
    rounds(run, MAX_DISK_HOLDS, dependencies=installing([False] * MAX_DISK_HOLDS, []))
    answered(run, TRY_AGAIN)
    actor = Actor(kind=ActorKind.CONTROLLER, id="test")
    task = run.task()
    for target in (TaskState.READY, TaskState.BLOCKED):
        task = run.store.advance(task, target, actor=actor, at=run.clock(), rationale="blocked")
    return run


def test_an_answered_run_question_does_not_make_its_task_resumable(tmp_path: Path) -> None:
    run = blocked_beside_a_run_question(tmp_path)
    store, run_id = run.store, run.run_id
    _, resumable, _ = resumable_in(store.tasks(run_id), store.questions(run_id), ())
    assert resumable == ()


def test_a_task_with_only_a_run_question_is_still_unasked(tmp_path: Path) -> None:
    run = blocked_beside_a_run_question(tmp_path)
    assert unasked_blocked(run.store.tasks(run.run_id), run.store.questions(run.run_id), ())


def test_a_task_with_only_a_run_question_is_given_its_own(tmp_path: Path) -> None:
    run = blocked_beside_a_run_question(tmp_path)
    heal(run.store, run.store.run(run.run_id), run.clock())
    (question,) = pending(run.store, run.run_id)
    assert question.task_id == "api"
    assert "Task api is blocked" in question.text

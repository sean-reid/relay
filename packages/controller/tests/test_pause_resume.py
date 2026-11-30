"""The owner pauses a run and resumes it, and the controller moves it to match."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from control_support import ask, attempt_states, go, once, playing, run_moves, task_states
from enduring_support import RETRY
from question_support import Ticking, asking
from slice_support import OWNER, Submit, scripted

from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_controller.control import PAUSED, RESUMED
from relay_controller.session import ControllerError
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.control import Wanted
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore

SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("docker went away"), Fault.SANDBOX
)


class Combined:
    """Runs checks locally, and counts the ones run in the combined tree."""

    isolated = False

    def __init__(self, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.runs = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if not tree.name.startswith("relay-combined-"):
            return LOCAL.execute(definition, tree, log)
        self.runs += 1
        if self.fail_first and self.runs == 1:
            log.write_text("")
            return SANDBOX
        return LOCAL.execute(definition, tree, log)


def test_a_pause_between_attempts_stops_before_the_next_and_names_the_owner(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    seen: list[str] = []
    assert once(store, run_id, clock, make=playing(seen)).state is RunState.RUNNING
    ask(store, run_id, Wanted.PAUSED, clock)
    run = go(store, run_id, clock, playing(seen))
    assert run.state is RunState.PAUSED
    assert seen == ["api-1"]
    moved = run_moves(store, run_id)[-1]
    assert (moved.new_state, moved.actor, moved.rationale) == ("paused", OWNER, PAUSED)
    for _ in range(10):
        assert go(store, run_id, clock, playing(seen)).state is RunState.PAUSED
    assert seen == ["api-1"]


def test_a_pause_that_arrives_during_an_attempt_lets_it_finish_and_then_pauses(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    seen: list[str] = []
    during = {"api": lambda: ask(store, run_id, Wanted.PAUSED, clock)}
    run = go(store, run_id, clock, playing(seen, during=during))
    assert run.state is RunState.PAUSED
    assert seen == ["api-1"]
    assert task_states(store, run_id) == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.READY,
        "guide": TaskState.PENDING,
    }
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]
    for _ in range(10):
        assert go(store, run_id, clock, playing(seen)).state is RunState.PAUSED
    assert seen == ["api-1"]


def finish(store: LocalStore, run_id: str, clock: Ticking, **options: Any) -> RunState:
    ask(store, run_id, Wanted.RUNNING, clock)
    return go(store, run_id, clock, **options).state


def test_a_run_paused_while_queued_goes_on_when_resumed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock).state is RunState.PAUSED
    assert not store.tasks(run_id)
    assert finish(store, run_id, clock) is RunState.PUBLISHING
    moved = [event for event in run_moves(store, run_id) if event.new_state == "queued"][-1]
    assert (moved.actor, moved.rationale) == (OWNER, RESUMED)


def test_a_run_paused_while_running_goes_on_when_resumed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    assert once(store, run_id, clock).state is RunState.RUNNING
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock).state is RunState.PAUSED
    assert finish(store, run_id, clock) is RunState.PUBLISHING
    assert set(task_states(store, run_id).values()) == {TaskState.ACCEPTED}


def test_a_run_paused_while_verifying_checks_again_when_resumed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock, runner = submit_slice(), Ticking(), Combined(fail_first=True)
    with pytest.raises(ControllerError):
        go(store, run_id, clock, enduring=True, runner=runner)
    assert store.run(run_id).state is RunState.VERIFYING
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock, enduring=True, runner=runner).state is RunState.PAUSED
    checked = runner.runs
    assert finish(store, run_id, clock, enduring=True, runner=runner) is RunState.PUBLISHING
    assert runner.runs > checked


def test_a_run_paused_while_publishing_runs_the_combined_check_again_when_resumed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock, runner = submit_slice(), Ticking(), Combined()
    assert go(store, run_id, clock, runner=runner).state is RunState.PUBLISHING
    checked = runner.runs
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock, runner=runner).state is RunState.PAUSED
    assert runner.runs == checked
    assert finish(store, run_id, clock, runner=runner) is RunState.PUBLISHING
    assert runner.runs > checked
    assert [e.new_state for e in run_moves(store, run_id)][-5:] == [
        "paused",
        "queued",
        "running",
        "verifying",
        "publishing",
    ]


def test_a_run_paused_while_waiting_on_an_answer_still_asks_it_when_resumed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    script = asking()
    assert go(store, run_id, clock, scripted(script)).state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock, scripted(script)).state is RunState.PAUSED
    assert finish(store, run_id, clock, make=scripted(script)) is RunState.NEEDS_INPUT
    (still,) = store.questions(run_id)
    assert still.pending
    assert still.question_id == question.question_id
    assert task_states(store, run_id)["api"] is TaskState.BLOCKED
    assert [e.new_state for e in run_moves(store, run_id)][-4:] == [
        "paused",
        "queued",
        "running",
        "needs_input",
    ]


def test_a_crash_in_an_attempt_with_a_pause_wanted_pauses_the_run_and_the_resume_retries_it(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()

    def crash() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        go(store, run_id, clock, playing([], during={"api": crash}))
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock).state is RunState.PAUSED
    assert task_states(store, run_id)["api"] is TaskState.RUNNING
    assert finish(store, run_id, clock, make=scripted(RETRY)) is RunState.PUBLISHING
    assert set(task_states(store, run_id).values()) == {TaskState.ACCEPTED}
    assert AttemptState.CRASHED in attempt_states(store, run_id)
    api = next(t for t in store.tasks(run_id) if t.task_id == "api")
    assert api.infrastructure_retries == 1


def test_the_deadline_passes_over_a_pause_and_a_resume_moves_it_by_the_pause(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    assert once(store, run_id, clock).state is RunState.RUNNING
    submitted = store.run(run_id).submitted_at
    clock.wait(timedelta(hours=1))
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock).state is RunState.PAUSED
    clock.wait(timedelta(hours=40))
    assert go(store, run_id, clock).state is RunState.PAUSED
    assert not [t for t in store.tasks(run_id) if t.state is TaskState.CANCELLED]
    ask(store, run_id, Wanted.RUNNING, clock)
    run = go(store, run_id, clock)
    assert run.state is RunState.PUBLISHING
    moves = run_moves(store, run_id)
    paused = next(e.at for e in moves if e.new_state == "paused")
    resumed = next(e.at for e in moves if e.prior_state == "paused")
    assert run.deadline_at == submitted + timedelta(hours=24) + (resumed - paused)
    assert resumed - paused > timedelta(hours=40)


def test_the_same_late_run_is_stopped_without_a_pause(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    assert once(store, run_id, clock).state is RunState.RUNNING
    clock.wait(timedelta(hours=41))
    assert go(store, run_id, clock).state is RunState.INCOMPLETE


def test_a_pause_that_overlaps_the_wait_on_an_answer_counts_once(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    script = asking()
    assert go(store, run_id, clock, scripted(script)).state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    clock.wait(timedelta(hours=2))
    ask(store, run_id, Wanted.PAUSED, clock)
    assert go(store, run_id, clock, scripted(script)).state is RunState.PAUSED
    clock.wait(timedelta(hours=4))
    store.answer_question(question, "The brief", OWNER, clock())
    clock.wait(timedelta(hours=4))
    ask(store, run_id, Wanted.RUNNING, clock)
    run = go(store, run_id, clock, scripted(script))
    resumed = next(e.at for e in run_moves(store, run_id) if e.prior_state == "paused")
    assert run.deadline_at == run.submitted_at + timedelta(hours=24) + (resumed - question.asked_at)


def test_a_double_resume_changes_nothing(store: LocalStore, submit_slice: Submit) -> None:
    run_id, clock = submit_slice(), Ticking()
    ask(store, run_id, Wanted.PAUSED, clock)
    go(store, run_id, clock)
    ask(store, run_id, Wanted.RUNNING, clock)
    run = go(store, run_id, clock)
    events = store.events(run_id)
    assert go(store, run_id, clock) == run
    assert store.events(run_id) == events

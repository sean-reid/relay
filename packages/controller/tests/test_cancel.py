"""The owner cancels a run: open work ends, accepted work stays, and nothing needs the workspace."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from control_support import (
    Clock,
    ask,
    attempt_states,
    branch,
    broken,
    go,
    once,
    playing,
    run_moves,
    task_states,
)
from question_support import Ticking, asking
from slice_support import GOOD, OWNER, Metered, Submit, scripted, stop_at

from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_controller.control import CANCEL_BLOCKER, CANCEL_CLOSED, CLOSER
from relay_controller.session import ControllerError
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.control import Wanted
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore

SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("docker went away"), Fault.SANDBOX
)
STATES = ["queued", "running", "verifying", "publishing", "needs_input", "paused"]


class Failing:
    """Runs checks locally, except that the first combined check cannot be judged."""

    isolated = False

    def __init__(self) -> None:
        self.runs = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if tree.name.startswith("relay-combined-"):
            self.runs += 1
            if self.runs == 1:
                log.write_text("")
                return SANDBOX
        return LOCAL.execute(definition, tree, log)


def reach(store: LocalStore, run_id: str, clock: Clock, state: str) -> None:
    if state == "running":
        once(store, run_id, clock)
    elif state == "verifying":
        with pytest.raises(ControllerError):
            go(store, run_id, clock, enduring=True, runner=Failing())
    elif state == "publishing":
        go(store, run_id, clock)
    elif state == "needs_input":
        go(store, run_id, clock, scripted(asking()))
    elif state == "paused":
        once(store, run_id, clock)
        ask(store, run_id, Wanted.PAUSED, clock)
        go(store, run_id, clock)
    assert store.run(run_id).state.value == state


def heads(store: LocalStore, run_id: str) -> tuple[Any, dict[str, str | None], str | None]:
    candidate = store.candidate(run_id)
    accepted = {t.task_id: t.accepted_commit for t in store.tasks(run_id)}
    repo = store.scratch.workspace(run_id) / "repo.git"
    return candidate, accepted, branch(store, run_id) if repo.is_dir() else None


@pytest.mark.parametrize("state", STATES)
def test_a_cancel_ends_the_run_and_keeps_what_was_accepted(
    store: LocalStore, submit_slice: Submit, state: str
) -> None:
    run_id, clock = submit_slice(), Ticking()
    reach(store, run_id, clock, state)
    before, tasks_before = heads(store, run_id), task_states(store, run_id)
    ask(store, run_id, Wanted.CANCELLED, clock)

    run = go(store, run_id, clock, broken)

    assert run.state is RunState.CANCELLED
    assert heads(store, run_id) == before
    after = task_states(store, run_id)
    for task_id, was in tasks_before.items():
        assert after[task_id] is (was if was is TaskState.ACCEPTED else TaskState.CANCELLED)
    for task in store.tasks(run_id):
        if task.state is TaskState.CANCELLED:
            assert task.blocker == CANCEL_BLOCKER
            assert task.lease is None or not task.lease.live(run.updated_at)
    assert all(not question.pending for question in store.questions(run_id))
    for question in store.questions(run_id):
        assert (question.answer, question.answered_by) == (CANCEL_CLOSED, CLOSER)
        assert str(question.answer).startswith(
            "Relay closed this question because the owner cancelled"
        )
    moved = run_moves(store, run_id)[-1]
    assert (moved.new_state, moved.actor, moved.rationale) == ("cancelled", OWNER, CANCEL_BLOCKER)
    assert store.publish_request(run_id) is None
    accepted = sum(state is TaskState.ACCEPTED for state in after.values())
    expected = "Cancelled." if not accepted else f"Cancelled; {accepted} accepted"
    summary = store.summaries([run_id])[run_id]
    assert (summary.blocker or "").startswith(expected)
    assert summary.tasks[TaskState.ACCEPTED] == accepted

    events = store.events(run_id)
    assert go(store, run_id, clock, broken) == run
    assert store.events(run_id) == events


def test_a_cancel_needs_no_workspace_or_worker(store: LocalStore, submit_slice: Submit) -> None:
    run_id, clock = submit_slice(), Ticking()
    ask(store, run_id, Wanted.CANCELLED, clock)
    assert go(store, run_id, clock, broken).state is RunState.CANCELLED
    assert not store.scratch.workspace(run_id).exists()


def interrupted_mid_attempt(store: LocalStore, run_id: str, clock: Clock) -> None:
    """A question waits on api, and a controller died inside the attempt of cli."""
    once(store, run_id, clock, make=scripted(asking()))

    def die() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        go(store, run_id, clock, playing([], asking(), {"cli": die}))
    assert attempt_states(store, run_id).count(AttemptState.RUNNING) == 1
    assert [q.pending for q in store.questions(run_id)] == [True]


WHERE = [
    "after an attempt is cancelled",
    "after a task is cancelled",
    "after the questions close",
    "before the run moves",
    "after the run moves",
]


def crash_at(patched: pytest.MonkeyPatch, store: LocalStore, where: str) -> None:
    real_advance, real_answer = store.advance, store.answer_question

    def advance(record: Any, target: Any, **kw: Any) -> Any:
        if where == "before the run moves" and target is RunState.CANCELLED:
            raise KeyboardInterrupt
        moved = real_advance(record, target, **kw)
        if (
            (where == "after an attempt is cancelled" and target is AttemptState.CANCELLED)
            or (where == "after a task is cancelled" and target is TaskState.CANCELLED)
            or (where == "after the run moves" and target is RunState.CANCELLED)
        ):
            raise KeyboardInterrupt
        return moved

    def answer(*args: Any, **kw: Any) -> Any:
        moved = real_answer(*args, **kw)
        if where == "after the questions close":
            raise KeyboardInterrupt
        return moved

    patched.setattr(store, "advance", advance)
    patched.setattr(store, "answer_question", answer)


@pytest.mark.parametrize("where", WHERE)
def test_a_cancel_interrupted_at_any_write_is_finished_by_the_next_call(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    run_id, clock = submit_slice(), Ticking()
    interrupted_mid_attempt(store, run_id, clock)
    before = heads(store, run_id)
    ask(store, run_id, Wanted.CANCELLED, clock)
    with monkeypatch.context() as patched:
        crash_at(patched, store, where)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, broken)
    assert (store.run(run_id).state is RunState.CANCELLED) == (where == "after the run moves")

    run = go(store, run_id, clock, broken)

    assert run.state is RunState.CANCELLED
    assert heads(store, run_id) == before
    assert set(attempt_states(store, run_id)) == {AttemptState.CANCELLED, AttemptState.REJECTED}
    after = task_states(store, run_id)
    assert after["api"] is TaskState.CANCELLED
    assert after["cli"] is TaskState.CANCELLED
    assert all(not question.pending for question in store.questions(run_id))
    moves = [(e.entity, e.task_id, e.attempt_id, e.new_state) for e in store.events(run_id)]
    assert len(moves) == len(set(moves))
    events = store.events(run_id)
    assert go(store, run_id, clock, broken) == run
    assert store.events(run_id) == events


class Cancelling(Metered):
    def __init__(self, store: LocalStore, run_id: str, clock: Clock, *rest: Any) -> None:
        super().__init__(*rest)
        self.ask: Callable[[], None] = lambda: ask(store, run_id, Wanted.CANCELLED, clock)

    def work(self, assignment: Any) -> Any:
        self.ask()
        return super().work(assignment)


def test_a_result_that_arrives_after_a_cancel_was_asked_is_discarded(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    evidence = FileEvidence(store.scratch)

    def make(workspace: Any) -> Any:
        return Cancelling(store, run_id, clock, evidence, GOOD, workspace)

    run = go(store, run_id, clock, make, evidence=evidence)

    assert run.state is RunState.CANCELLED
    assert attempt_states(store, run_id) == [AttemptState.CANCELLED]
    (attempt,) = store.attempts(run_id, "api")
    assert isinstance(attempt, AttemptRecord)
    assert attempt.result is None
    assert attempt.checks == ()
    shown = [e.new_state for e in store.events(run_id) if e.attempt_id == attempt.attempt_id]
    assert "submitted" not in shown
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.integrated == ()
    assert candidate.head == run.source_commit
    assert set(task_states(store, run_id).values()) == {TaskState.CANCELLED}
    assert evidence.read_one(run_id, "api", attempt.attempt_id) is not None
    assert store.summaries([run_id])[run_id].settled_usd == Decimal("0.0125")


def test_a_cancel_during_an_attempt_keeps_the_tasks_accepted_before_it(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    seen: list[str] = []
    during = {"cli": lambda: ask(store, run_id, Wanted.CANCELLED, clock)}
    run = go(store, run_id, clock, playing(seen, during=during))
    assert run.state is RunState.CANCELLED
    states = task_states(store, run_id)
    assert states["api"] is TaskState.ACCEPTED
    assert states["cli"] is TaskState.CANCELLED
    assert "guide" in states
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]
    assert seen == ["api-1", "cli-1"]


def test_a_cancel_wins_over_a_deadline_that_has_passed(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    once(store, run_id, clock)
    clock.now = clock.now.replace(year=2027)
    ask(store, run_id, Wanted.CANCELLED, clock)
    assert go(store, run_id, clock, broken).state is RunState.CANCELLED


def test_a_cancel_after_an_attempt_was_integrated_keeps_its_task_accepted(
    store: LocalStore,
    submit_slice: Submit,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id, clock = submit_slice(), Ticking()
    with monkeypatch.context() as patched:
        stop_at(patched, "_accept_task")
        with pytest.raises(KeyboardInterrupt):
            once(store, run_id, clock)
    assert task_states(store, run_id)["api"] is TaskState.VERIFYING
    assert attempt_states(store, run_id) == [AttemptState.ACCEPTED]
    candidate = store.candidate(run_id)
    assert candidate is not None
    (step,) = candidate.integrated
    ask(store, run_id, Wanted.CANCELLED, clock)

    run = go(store, run_id, clock, broken)

    assert run.state is RunState.CANCELLED
    (api,) = (task for task in store.tasks(run_id) if task.task_id == "api")
    assert api.state is TaskState.ACCEPTED
    assert api.accepted_commit == step.candidate_commit
    assert api.bundle is None
    assert "task api was accepted with no bundle of its commit" in capsys.readouterr().err
    assert api.lease is None or not api.lease.live(run.updated_at)
    assert store.candidate(run_id) == candidate
    summary = store.summaries([run_id])[run_id]
    assert summary.tasks[TaskState.ACCEPTED] == 1
    assert (summary.blocker or "").startswith("Cancelled; 1 accepted")
    events = store.events(run_id)
    assert go(store, run_id, clock, broken) == run
    assert store.events(run_id) == events


def test_a_cancel_settles_a_candidate_with_budget_left_that_no_verdict_reached(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(), Ticking()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_judge")
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock)
    (open_attempt,) = store.attempts(run_id, "api")
    assert open_attempt.state is AttemptState.SUBMITTED
    assert open_attempt.result is not None
    assert not open_attempt.result.budget_spent
    ask(store, run_id, Wanted.CANCELLED, clock)
    assert go(store, run_id, clock, broken).state is RunState.CANCELLED
    assert attempt_states(store, run_id) == [AttemptState.CANCELLED]

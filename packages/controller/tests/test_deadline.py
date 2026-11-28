"""A run past its deadline is stopped: open tasks cancel, accepted work stays, downtime counts."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from enduring_support import RETRY, interrupt_api
from question_support import ASK, Ticking
from slice_support import GOOD, OWNER, SLICE, T0, Submit, altered, scripted

from bundle_fixture import seam
from relay_controller.enduring import wake
from relay_controller.local import _Session, carry
from relay_controller.main import main
from relay_controller.session import CONTROLLER
from relay_controller.stopping import CLOSED, DEADLINE
from relay_domain.events import EntityKind
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_store.local import LocalStore
from relay_store.summary import last_rationale

DAY = timedelta(hours=24)


def go(
    store: LocalStore, run_id: str, clock: Callable[[], datetime], script: Any = GOOD, **kw: Any
) -> RunRecord:
    return carry(*seam(store), run_id, scripted(script), clock, **kw)


def task_states(store: LocalStore, run_id: str) -> dict[str, TaskState]:
    return {t.task_id: t.state for t in store.tasks(run_id)}


def after_the_first_attempt(patched: pytest.MonkeyPatch, clock: Ticking, wait: timedelta) -> None:
    real = _Session._attempt
    done: list[str] = []

    def attempt(self: _Session, record: Any) -> None:
        real(self, record)
        done.append(record.task_id)
        if len(done) == 1:
            clock.wait(wait)

    patched.setattr(_Session, "_attempt", attempt)


def test_a_clock_that_passes_the_deadline_between_attempts_stops_the_run(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(), Ticking()
    after_the_first_attempt(monkeypatch, clock, DAY)
    run = go(store, run_id, clock)
    assert run.state is RunState.INCOMPLETE
    assert task_states(store, run_id) == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.CANCELLED,
        "guide": TaskState.CANCELLED,
    }
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]
    assert {t.blocker for t in store.tasks(run_id) if t.state is TaskState.CANCELLED} == {DEADLINE}
    assert last_rationale(store, run_id, RunState.INCOMPLETE) == DEADLINE
    summary = store.summaries([run_id])[run_id]
    assert summary.blocker == DEADLINE

    events, tasks = store.events(run_id), store.tasks(run_id)
    assert go(store, run_id, clock) == run
    assert store.events(run_id) == events
    assert store.tasks(run_id) == tasks


def test_a_run_with_nothing_accepted_ends_failed(store: LocalStore, submit_slice: Submit) -> None:
    run_id, clock = submit_slice(), Ticking()
    clock.wait(DAY + timedelta(hours=1))
    seen: list[str] = []

    class Silent:
        def work(self, assignment: Any) -> Any:
            seen.append(assignment.task.id)
            raise AssertionError("no attempt starts")

    run = carry(*seam(store), run_id, lambda workspace: Silent(), clock)
    assert run.state is RunState.FAILED
    assert seen == []
    assert set(task_states(store, run_id).values()) == {TaskState.CANCELLED}
    assert last_rationale(store, run_id, RunState.FAILED) == DEADLINE
    assert [e.new_state for e in store.events(run_id) if e.entity is EntityKind.RUN][-2:] == [
        "running",
        "failed",
    ]


def test_a_run_that_expired_while_the_process_was_down_stops_before_starting_anything(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    first = go(store, run_id, clock, pace=lambda run: True)
    assert first.state is RunState.RUNNING
    clock.wait(DAY)
    started: list[str] = []

    class Counting:
        def work(self, assignment: Any) -> Any:
            started.append(assignment.task.id)
            raise AssertionError("no attempt starts")

    run = carry(*seam(store), run_id, lambda workspace: Counting(), clock)
    assert run.state is RunState.INCOMPLETE
    assert started == []
    assert task_states(store, run_id) == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.CANCELLED,
        "guide": TaskState.CANCELLED,
    }


def test_a_run_waiting_on_an_answer_does_not_expire_and_gets_the_wait_back(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    script = altered(api=(ASK, *GOOD.tasks["api"]))
    waiting = go(store, run_id, clock, script, pace=lambda run: True)
    assert waiting.state is RunState.RUNNING
    (question,) = store.questions(run_id)
    manifest = store.manifest(waiting.input_revision)
    assert "api" not in manifest.task("cli").depends_on
    assert task_states(store, run_id)["cli"] is TaskState.READY
    clock.wait(DAY + timedelta(hours=6))
    blocked = go(store, run_id, clock, script)
    assert blocked.state is RunState.NEEDS_INPUT
    assert go(store, run_id, clock, script).state is RunState.NEEDS_INPUT
    answered = store.answer_question(question, "The brief", OWNER, clock())
    assert answered.answered_at is not None
    held = answered.answered_at - question.asked_at
    assert held > DAY
    clock.now = blocked.submitted_at + DAY + held - timedelta(minutes=1)
    run = go(store, run_id, clock, script)
    assert run.state is RunState.PUBLISHING
    assert run.deadline_at == blocked.submitted_at + DAY + held


def test_the_answered_wait_is_all_the_time_a_run_gets_back(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    script = altered(api=(ASK, *GOOD.tasks["api"]))
    blocked = go(store, run_id, clock, script)
    assert blocked.state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    clock.wait(timedelta(hours=10))
    answered = store.answer_question(question, "The brief", OWNER, clock())
    assert answered.answered_at is not None
    held = answered.answered_at - question.asked_at
    clock.now = blocked.submitted_at + DAY + held + timedelta(minutes=1)
    run = go(store, run_id, clock, script)
    assert run.state is RunState.INCOMPLETE
    assert task_states(store, run_id)["api"] is TaskState.CANCELLED


def test_a_stop_closes_a_question_still_pending_on_a_task_it_cancels(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    go(store, run_id, clock, pace=lambda run: True)
    late = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text="Which one?"),
        run_id=run_id,
        task_id="cli",
        attempt_id="cli-1",
        number=1,
        position=1,
        asked_by=Asker.CONTROLLER,
        at=clock() + 10 * DAY,
    )
    store.ask([late])
    clock.wait(DAY)
    run = go(store, run_id, clock)
    assert run.state is RunState.INCOMPLETE
    (stored,) = store.questions(run_id)
    assert not stored.pending
    assert (stored.answer, stored.answered_by) == (CLOSED, CONTROLLER)
    assert store.pending_questions().questions == ()
    assert store.summaries([run_id])[run_id].blocker == DEADLINE


@pytest.mark.parametrize(
    "where", ["after a task is cancelled", "before the questions close", "before the run moves"]
)
def test_a_stop_interrupted_at_any_step_is_finished_by_the_next_call_without_a_repeat(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    run_id, clock = submit_slice(), Ticking()
    go(store, run_id, clock, pace=lambda run: True)
    clock.wait(DAY)
    with monkeypatch.context() as patched:
        real_move, real_run = _Session._move, _Session._move_run

        def move(self: _Session, record: Any, target: Any, *args: Any, **kw: Any) -> Any:
            moved = real_move(self, record, target, *args, **kw)
            if where == "after a task is cancelled" and target is TaskState.CANCELLED:
                raise KeyboardInterrupt
            return moved

        def move_run(self: _Session, target: Any, *args: Any, **kw: Any) -> Any:
            if where == "before the run moves" and target is RunState.INCOMPLETE:
                raise KeyboardInterrupt
            return real_run(self, target, *args, **kw)

        def close(self: _Session) -> None:
            raise KeyboardInterrupt

        patched.setattr(_Session, "_move", move)
        patched.setattr(_Session, "_move_run", move_run)
        if where == "before the questions close":
            patched.setattr(_Session, "_close_questions", close)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock)
    assert store.run(run_id).state is RunState.RUNNING
    run = go(store, run_id, clock)
    assert run.state is RunState.INCOMPLETE
    assert task_states(store, run_id) == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.CANCELLED,
        "guide": TaskState.CANCELLED,
    }
    moves = [(e.entity, e.task_id, e.attempt_id, e.new_state) for e in store.events(run_id)]
    assert len(moves) == len(set(moves))
    assert go(store, run_id, clock) == run


class Still:
    """A clock that reads where it was set."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def one_hour(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=1, max_infrastructure_retries=2)


def test_a_deadline_stops_a_run_whose_only_open_task_is_backing_off(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(one_hour), Still(T0 + timedelta(minutes=30))
    with monkeypatch.context() as patched:
        interrupt_api(patched)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, RETRY, enduring=True)
    clock.now = T0 + timedelta(minutes=59, seconds=50)
    waiting = go(store, run_id, clock, RETRY, enduring=True)
    assert waiting.state is RunState.RUNNING
    assert task_states(store, run_id) == {
        "api": TaskState.READY,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.PENDING,
    }
    clock.now = T0 + timedelta(hours=1, seconds=5)
    assert wake(store, run_id, clock.now) == T0 + timedelta(minutes=60, seconds=20)
    run = go(store, run_id, clock, RETRY, enduring=True)
    assert run.state is RunState.INCOMPLETE
    assert task_states(store, run_id) == {
        "api": TaskState.CANCELLED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.CANCELLED,
    }
    assert wake(store, run_id, clock.now) is None


def test_the_command_stops_a_run_whose_deadline_has_passed(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice()
    where = ["--store", str(store.root), "--script", str(SLICE / "script.json")]
    assert main(["run", run_id, *where]) == 1
    assert capsys.readouterr().out == f"run {run_id}  failed\n"
    assert last_rationale(store, run_id, RunState.FAILED) == DEADLINE

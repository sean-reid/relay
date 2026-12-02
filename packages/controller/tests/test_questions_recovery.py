"""Interrupted resumes, results that ask by any status, the asking cap, and the stuck rule's edges."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from question_support import (
    ASK,
    ASKED,
    WRONG,
    Recording,
    Slice,
    Ticking,
    asking,
)
from question_support import (
    backend as backend,
)
from question_support import (
    slice_run as slice_run,
)
from slice_support import GOOD, OWNER, altered, stop_at, write

from records_fixture import damage
from relay_controller import feedback
from relay_controller.local import carry
from relay_controller.questions import waiting_lines, workability, workable
from relay_controller.scripted import Script, Step
from relay_controller.session import Session
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.questions import (
    LEGACY_DROP,
    MAX_CHOICES,
    STOP,
    AskedQuestion,
    Asker,
    QuestionKind,
)
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import Backend
from repo_fixture import Repo

BOTH_ASK = altered(
    api=(ASK, *GOOD.tasks["api"]),
    cli=(ASK, *GOOD.tasks["cli"]),
)


def interrupt(
    monkeypatch: pytest.MonkeyPatch, name: str, when: Callable[..., bool], *, after: bool
) -> None:
    """Raise KeyboardInterrupt around the first call of `Session.name` that `when` picks."""
    real = getattr(Session, name)
    fired: list[bool] = []

    def wrapper(self: Session, *args: Any, **kwargs: Any) -> Any:
        picked = not fired and when(*args)
        if picked and not after:
            fired.append(True)
            raise KeyboardInterrupt
        out = real(self, *args, **kwargs)
        if picked:
            fired.append(True)
            raise KeyboardInterrupt
        return out

    monkeypatch.setattr(Session, name, wrapper)


def answer_all(run: Slice) -> None:
    for index, _ in enumerate(run.questions):
        run.answer("The brief", index)


def test_a_crash_after_the_run_is_queued_is_finished_by_the_next_call(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_run.carry(BOTH_ASK)
    answer_all(slice_run)
    with monkeypatch.context() as patched:
        stop_at(patched, "_resume_tasks")
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(BOTH_ASK)
    stored = slice_run.backend.records.run(slice_run.run_id)
    assert stored.state is RunState.QUEUED
    assert set(slice_run.states().values()) == {TaskState.BLOCKED, TaskState.PENDING}
    run = slice_run.carry(BOTH_ASK)
    assert run.state is RunState.PUBLISHING
    assert run.deadline_at == stored.deadline_at


def test_a_crash_between_two_resumed_tasks_is_finished_by_the_next_call(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_run.carry(BOTH_ASK)
    answer_all(slice_run)
    with monkeypatch.context() as patched:
        interrupt(patched, "_move", lambda _, target, *a: target is TaskState.READY, after=True)
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(BOTH_ASK)
    assert sorted(slice_run.states().values(), key=str) == [
        TaskState.BLOCKED,
        TaskState.PENDING,
        TaskState.READY,
    ]
    assert slice_run.carry(BOTH_ASK).state is RunState.PUBLISHING


def test_a_crash_after_the_run_is_queued_and_before_it_runs_is_finished(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_run.carry(asking())
    slice_run.answer("The brief")
    with monkeypatch.context() as patched:
        interrupt(patched, "_move_run", lambda target, *a: target is RunState.RUNNING, after=False)
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(asking())
    assert slice_run.backend.records.run(slice_run.run_id).state is RunState.QUEUED
    assert slice_run.states()["api"] is TaskState.READY
    assert slice_run.carry(asking()).state is RunState.PUBLISHING


def test_a_crash_after_a_question_is_stored_and_before_its_task_blocks_is_finished(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        stop_at(patched, "_block")
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(asking())
    assert len(slice_run.questions) == 1
    assert slice_run.states()["api"] is TaskState.RUNNING
    run = slice_run.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    assert len(slice_run.questions) == 1
    assert slice_run.states()["api"] is TaskState.BLOCKED
    slice_run.answer("The brief")
    assert slice_run.carry(asking()).state is RunState.PUBLISHING


def stuck_then_drop(slice_run: Slice) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.answer(STOP)


@pytest.mark.parametrize("where", ["after the run write", "after the task fails"])
def test_a_drop_interrupted_mid_resume_still_cancels_its_dependants(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    stuck_then_drop(slice_run)
    with monkeypatch.context() as patched:
        if where == "after the run write":
            stop_at(patched, "_resume_tasks")
        else:
            interrupt(
                patched, "_move", lambda _, target, *a: target is TaskState.FAILED, after=True
            )
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(script)
    run = slice_run.carry(script)
    assert run.state is RunState.INCOMPLETE
    assert slice_run.states() == {
        "api": TaskState.FAILED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.CANCELLED,
    }


def test_a_waiting_run_that_holds_a_ready_task_can_be_worked(slice_run: Slice) -> None:
    slice_run.carry(asking())
    records = slice_run.backend.records
    (api,) = [t for t in records.tasks(slice_run.run_id) if t.task_id == "api"]
    records.advance(api, TaskState.READY, actor=OWNER, at=slice_run.clock(), rationale="a crash")
    assert workable(records, slice_run.run_id)
    assert slice_run.carry(asking()).state is RunState.PUBLISHING


@pytest.mark.parametrize(
    "step",
    [
        write("src/api.txt", "reach\n", status=ResultStatus.CANDIDATE, questions=(ASKED,)),
        Step(status=ResultStatus.BLOCKED, summary="could not decide", questions=(ASKED,)),
    ],
    ids=["candidate", "blocked"],
)
def test_a_result_with_questions_is_an_ask_whatever_its_status(
    slice_run: Slice, step: Step
) -> None:
    script = altered(api=(step, *GOOD.tasks["api"]))
    run = slice_run.carry(script)
    assert run.state is RunState.NEEDS_INPUT
    assert slice_run.states()["api"] is TaskState.BLOCKED
    (question,) = slice_run.questions
    assert (question.text, question.asked_by) == (ASKED.text, Asker.WORKER)
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert (task.attempts, task.semantic_attempts, task.accepted_commit) == (1, 0, None)
    candidate = slice_run.backend.records.candidate(slice_run.run_id)
    assert candidate is not None
    assert [s.task_id for s in candidate.integrated] == ["cli"]
    slice_run.answer("The brief")
    assert slice_run.carry(script).state is RunState.PUBLISHING


def test_an_ask_by_candidate_survives_a_crash_before_the_block(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = write("src/api.txt", "reach\n", status=ResultStatus.CANDIDATE, questions=(ASKED,))
    script = altered(api=(step, *GOOD.tasks["api"]))
    with monkeypatch.context() as patched:
        stop_at(patched, "_block")
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(script)
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    assert slice_run.states()["api"] is TaskState.BLOCKED
    assert len(slice_run.questions) == 1


def test_a_free_text_answer_near_the_drop_choice_does_not_drop_the_task(
    slice_run: Slice,
) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    (question,) = slice_run.questions
    assert f'Choose "{STOP}" exactly to fail the task' in question.text
    slice_run.answer("drop it")
    assert slice_run.carry(script).state is RunState.PUBLISHING
    assert slice_run.states()["api"] is TaskState.ACCEPTED


def test_a_worker_question_that_offers_the_old_drop_label_does_not_drop(
    slice_run: Slice,
) -> None:
    offer = AskedQuestion(kind=QuestionKind.SCOPE, text="Go on?", choices=(LEGACY_DROP, "Go on"))
    step = Step(status=ResultStatus.BLOCKED, summary="a doubt", questions=(offer,))
    script = altered(api=(step, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.answer(LEGACY_DROP)
    assert slice_run.carry(script).state is RunState.PUBLISHING
    assert slice_run.states()["api"] is TaskState.ACCEPTED


def test_a_controller_question_stored_with_the_old_label_still_drops(slice_run: Slice) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    (stuck,) = slice_run.questions
    old = stuck.model_copy(update={"choices": ("Try again", LEGACY_DROP)})
    slice_run.backend.records.answer_question(old, LEGACY_DROP, OWNER, slice_run.clock())
    assert slice_run.carry(script).state is RunState.INCOMPLETE
    assert slice_run.states()["api"] is TaskState.FAILED


def offering(*choices: str) -> Script:
    offer = AskedQuestion(kind=QuestionKind.SCOPE, text="Which way?", choices=choices)
    step = Step(status=ResultStatus.BLOCKED, summary="a doubt", questions=(offer,))
    return altered(api=(step, *GOOD.tasks["api"]))


def stop_worker_question(slice_run: Slice) -> Script:
    script = offering("Go on", "Cancel this task")
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    (asked,) = slice_run.questions
    assert asked.asked_by is Asker.WORKER
    assert asked.choices == ("Go on", "Cancel this task", STOP)
    slice_run.answer(STOP)
    return script


def assert_stopped_after_one_attempt(slice_run: Slice) -> None:
    run = slice_run.carry(offering("Go on", "Cancel this task"))
    assert run.state is RunState.INCOMPLETE
    assert slice_run.states() == {
        "api": TaskState.FAILED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.CANCELLED,
    }
    assert [a.number for a in slice_run.backend.records.attempts(slice_run.run_id, "api")] == [1]
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert task.blocker == "the owner dropped the task"
    assert task.state is TaskState.FAILED


def test_stopping_a_workers_question_fails_the_task_and_starts_no_attempt(
    slice_run: Slice,
) -> None:
    stop_worker_question(slice_run)
    assert_stopped_after_one_attempt(slice_run)
    assert len([a for a in slice_run.seen if a.task.id == "api"]) == 1


@pytest.mark.parametrize("where", ["after the run write", "after the task fails"])
def test_a_stop_of_a_workers_question_interrupted_mid_resume_is_finished_by_the_next_call(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    script = stop_worker_question(slice_run)
    with monkeypatch.context() as patched:
        if where == "after the run write":
            stop_at(patched, "_resume_tasks")
        else:
            interrupt(
                patched, "_move", lambda _, target, *a: target is TaskState.FAILED, after=True
            )
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(script)
    assert_stopped_after_one_attempt(slice_run)


def test_the_stop_choice_is_stored_once_and_last_on_every_question_that_is_asked(
    slice_run: Slice,
) -> None:
    labels = tuple(f"Way {n}" for n in range(MAX_CHOICES))
    assert (
        slice_run.carry(
            offering(
                *labels,
            )
        ).state
        is RunState.NEEDS_INPUT
    )
    (full,) = slice_run.questions
    assert full.choices == (*labels, STOP)


def test_a_worker_copy_of_the_stop_choice_is_dropped_so_the_reserved_one_stands_last(
    slice_run: Slice,
) -> None:
    slice_run.carry(offering(" stop THIS task", "Go on", "Wait"))
    (asked,) = slice_run.questions
    assert asked.choices == ("Go on", "Wait", STOP)


def test_a_blocked_question_of_the_controllers_offers_try_again_then_stop(
    slice_run: Slice,
) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    (stuck,) = slice_run.questions
    assert stuck.choices == ("Try again", STOP)


def test_a_second_wait_shifts_the_deadline_by_that_wait_only(backend: Backend, repo: Repo) -> None:
    clock = Ticking()
    run = Slice(backend, repo, clock)
    script = altered(api=(ASK, ASK, *GOOD.tasks["api"]))
    first = run.carry(script)
    clock.wait(timedelta(hours=2))
    run.answer("a")
    second = run.carry(script)
    assert second.state is RunState.NEEDS_INPUT
    assert (
        timedelta(hours=2) <= second.deadline_at - first.deadline_at < timedelta(hours=2, minutes=1)
    )
    clock.wait(timedelta(hours=3))
    run.answer("b", 1)
    third = run.carry(script)
    assert third.state is RunState.PUBLISHING
    assert (
        timedelta(hours=3) <= third.deadline_at - second.deadline_at < timedelta(hours=3, minutes=1)
    )


def test_time_after_the_answer_before_the_run_resumes_is_not_credited(
    backend: Backend, repo: Repo
) -> None:
    clock = Ticking()
    run = Slice(backend, repo, clock)
    first = run.carry(asking())
    clock.wait(timedelta(hours=2))
    answered = run.answer("a").answered_at
    assert answered is not None
    asked = run.questions[0].asked_at
    clock.wait(timedelta(hours=6))
    resumed = run.carry(asking())
    assert resumed.state is RunState.PUBLISHING
    assert resumed.deadline_at == first.deadline_at + (answered - asked)
    assert resumed.deadline_at - first.deadline_at < timedelta(hours=3)


def test_a_wait_while_another_task_kept_the_run_running_is_credited(
    backend: Backend, repo: Repo
) -> None:
    clock = Ticking()
    run = Slice(backend, repo, clock)
    script = altered(api=(ASK, *GOOD.tasks["api"]))
    slow_from: list[datetime] = []

    def worker(workspace: Workspace) -> Worker:
        class Slow(Recording):
            def work(self, assignment: Assignment) -> TaskResult:
                if assignment.task.id == "cli":
                    slow_from.append(clock())
                    clock.wait(timedelta(hours=5))
                return super().work(assignment)

        return Slow(script, workspace, run.seen)

    def carry_again() -> RunRecord:
        return carry(
            backend.records,
            backend.inputs,
            backend.scratch,
            run.run_id,
            worker,
            clock,
            evidence=backend.evidence,
        )

    first = carry_again()
    assert first.state is RunState.NEEDS_INPUT
    asked = run.questions[0].asked_at
    assert slow_from
    assert asked < slow_from[0]
    answered = run.answer("a").answered_at
    assert answered is not None
    assert answered - asked >= timedelta(hours=5)
    resumed = carry_again()
    assert resumed.deadline_at == first.deadline_at + (answered - asked)


def test_running_again_with_questions_pending_leaves_the_deadline_alone(
    backend: Backend, repo: Repo
) -> None:
    clock = Ticking()
    run = Slice(backend, repo, clock)
    first = run.carry(asking())
    clock.wait(timedelta(hours=4))
    again = run.carry(asking())
    assert again.deadline_at == first.deadline_at
    assert backend.records.run(run.run_id).deadline_at == first.deadline_at


def test_the_stuck_rule_does_not_fire_when_no_attempt_remains(backend: Backend, repo: Repo) -> None:
    tight = Slice(backend, repo, Ticking(), limit=2)
    tight.carry(altered(api=(WRONG, WRONG, *GOOD.tasks["api"])))
    assert tight.states()["api"] is TaskState.FAILED
    assert tight.questions == ()


def test_the_stuck_rule_compares_across_an_attempt_that_crashed(slice_run: Slice) -> None:
    script = altered(api=(WRONG, Step(crash=True), WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    (question,) = slice_run.questions
    assert question.kind is QuestionKind.STUCK
    assert question.attempt_id == "api-3"
    assert "as attempt 1" in question.text
    states = [a.state for a in slice_run.backend.records.attempts(slice_run.run_id, "api")]
    assert states == [AttemptState.REJECTED, AttemptState.CRASHED, AttemptState.REJECTED]


def test_the_stuck_rule_does_not_compare_across_an_attempt_that_asked(slice_run: Slice) -> None:
    script = altered(api=(WRONG, ASK, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.answer("The brief")
    run = slice_run.carry(script)
    assert run.state is RunState.PUBLISHING
    assert [q.kind for q in slice_run.questions] == [QuestionKind.CONFLICT]
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert (task.attempts, task.semantic_attempts) == (4, 2)


def test_a_crash_after_the_only_task_is_resumed_leaves_a_queued_run(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_run.carry(asking())
    slice_run.answer("The brief")
    with monkeypatch.context() as patched:
        interrupt(patched, "_move", lambda _, target, *a: target is TaskState.READY, after=True)
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(asking())
    assert slice_run.backend.records.run(slice_run.run_id).state is RunState.QUEUED
    assert slice_run.states()["api"] is TaskState.READY
    assert slice_run.carry(asking()).state is RunState.PUBLISHING


@pytest.mark.parametrize(
    "near_miss", [STOP.lower(), STOP + " ", " " + STOP, STOP.upper(), LEGACY_DROP.lower()]
)
def test_an_answer_that_is_not_the_exact_label_does_not_fail_the_task(
    slice_run: Slice, near_miss: str
) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.answer(near_miss)
    assert slice_run.carry(script).state is RunState.PUBLISHING
    assert slice_run.states()["api"] is TaskState.ACCEPTED


def test_the_exact_label_fails_the_task(slice_run: Slice) -> None:
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.answer(STOP)
    assert slice_run.carry(script).state is RunState.INCOMPLETE
    assert slice_run.states()["api"] is TaskState.FAILED


def test_a_crash_after_an_asking_attempt_is_submitted_finishes_the_ask(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        interrupt(
            patched, "_move", lambda _, target, *a: target is AttemptState.SUBMITTED, after=True
        )
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(asking())
    assert not slice_run.questions
    run = slice_run.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    assert slice_run.states()["api"] is TaskState.BLOCKED
    (question,) = slice_run.questions
    assert question.attempt_id == "api-1"
    states = [a.state for a in slice_run.backend.records.attempts(slice_run.run_id, "api")]
    assert states == [AttemptState.REJECTED]
    slice_run.answer("The brief")
    assert slice_run.carry(asking()).state is RunState.PUBLISHING
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert (task.attempts, task.semantic_attempts, task.infrastructure_retries) == (2, 0, 0)


def test_a_fenced_attempt_whose_questions_were_never_stored_is_not_an_ask(
    slice_run: Slice,
) -> None:
    slice_run.carry(asking())
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert feedback.asked(attempt)
    fenced = attempt.model_copy(update={"state": AttemptState.FENCED})
    assert not feedback.asked(fenced)
    assert feedback.earlier_failure([fenced, fenced]) is None
    assert feedback.failures(fenced) != ()


def test_a_blocked_task_with_a_damaged_question_beside_an_answered_one_does_not_resume(
    slice_run: Slice,
) -> None:
    two = Step(
        status=ResultStatus.BLOCKED,
        summary="two doubts",
        questions=(
            ASKED,
            AskedQuestion(
                kind=QuestionKind.SCOPE, text="May I touch the build?", choices=("Yes", "No")
            ),
        ),
    )
    script = altered(api=(two, *GOOD.tasks["api"]))
    slice_run.carry(script)
    first, second = slice_run.questions
    slice_run.answer("The brief", 0)
    damage(slice_run.backend.records, second)
    events = slice_run.backend.records.events(slice_run.run_id)
    assert not workable(slice_run.backend.records, slice_run.run_id)
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    assert slice_run.backend.records.events(slice_run.run_id) == events
    found = workability(slice_run.backend.records, slice_run.backend.records.run(slice_run.run_id))
    assert waiting_lines(found, slice_run.run_id) == [
        f"damaged  run {slice_run.run_id}  task api  question {second.question_id}"
    ]
    assert first.question_id != second.question_id


def test_a_blocked_task_whose_only_question_is_damaged_reports_it_and_changes_nothing(
    slice_run: Slice,
) -> None:
    slice_run.carry(asking())
    (only,) = slice_run.questions
    damage(slice_run.backend.records, only)
    events = slice_run.backend.records.events(slice_run.run_id)
    for _ in range(2):
        assert slice_run.carry(asking()).state is RunState.NEEDS_INPUT
        assert slice_run.backend.records.events(slice_run.run_id) == events
        assert not slice_run.questions
        assert slice_run.backend.records.damaged_questions(slice_run.run_id) == (only.question_id,)

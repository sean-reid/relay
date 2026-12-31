"""A stop takes effect when it is answered, closes what else the task asked, and is told calmly
only when nothing else failed the run."""

import pytest
from question_support import Slice
from question_support import backend as backend
from question_support import slice_run as slice_run
from slice_support import GOOD, altered

from relay_controller.questions import (
    STOPPED_CLOSED,
    ask,
    heal,
    workability,
    workable,
    worth_asking,
)
from relay_controller.scripted import Script, Step
from relay_controller.stopped import owner_stopped
from relay_domain.questions import STOP, AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState

FIRST = AskedQuestion(kind=QuestionKind.SCOPE, text="First?", choices=("Yes", "No"))
SECOND = AskedQuestion(kind=QuestionKind.SCOPE, text="Second?", choices=("Yes", "No"))


def two_questions() -> Script:
    step = Step(status=ResultStatus.BLOCKED, summary="two doubts", questions=(FIRST, SECOND))
    return altered(api=(step, *GOOD.tasks["api"]))


def test_a_stop_on_one_question_makes_the_run_workable_and_empties_the_waiting_list(
    slice_run: Slice,
) -> None:
    script = two_questions()
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    assert not workable(slice_run.backend.records, slice_run.run_id)
    slice_run.answer(STOP)
    records = slice_run.backend.records
    assert workable(records, slice_run.run_id)
    found = workability(records, records.run(slice_run.run_id))
    assert found.waiting == ()
    assert found.resumable == ("api",)


def test_a_stop_fails_the_task_at_once_and_closes_the_question_still_open(
    slice_run: Slice,
) -> None:
    script = two_questions()
    slice_run.carry(script)
    slice_run.answer(STOP)
    run = slice_run.carry(script)
    assert run.state is RunState.INCOMPLETE
    assert slice_run.states()["api"] is TaskState.FAILED
    first, second = slice_run.questions
    assert not first.pending
    assert not second.pending
    assert second.answer == STOPPED_CLOSED
    assert second.answer.startswith("Relay closed this question because the owner stopped")
    assert second.answered_by is not None
    assert second.answered_by.id == "stop"
    assert [a.number for a in slice_run.backend.records.attempts(slice_run.run_id, "api")] == [1]


def test_a_worker_that_offers_only_the_stop_label_and_one_other_is_giving_up() -> None:
    assert not worth_asking(
        AskedQuestion(kind=QuestionKind.SCOPE, text="Go?", choices=(STOP, "Go on"))
    )
    assert not worth_asking(
        AskedQuestion(kind=QuestionKind.SCOPE, text="Go?", choices=(" stop this TASK", "Go on"))
    )
    assert worth_asking(
        AskedQuestion(kind=QuestionKind.SCOPE, text="Go?", choices=(STOP, "Go on", "Wait"))
    )


def test_a_question_already_stored_is_unchanged_by_storing_it_again(slice_run: Slice) -> None:
    slice_run.carry(two_questions())
    before = slice_run.questions
    ask(slice_run.backend.records, list(before))
    assert slice_run.questions == before
    assert all(q.choices.index(STOP) == len(q.choices) - 1 for q in before)
    heal(
        slice_run.backend.records,
        slice_run.backend.records.run(slice_run.run_id),
        slice_run.clock(),
    )
    assert slice_run.questions == before


def failed_other_way() -> Script:
    gave_up = tuple(
        Step(status=ResultStatus.FAILED, summary=f"could not do it, try {n}") for n in range(4)
    )
    step = Step(status=ResultStatus.BLOCKED, summary="a doubt", questions=(FIRST, SECOND))
    return altered(api=(step, *GOOD.tasks["api"]), cli=gave_up)


def stopped_run(slice_run: Slice, script: Script, *, answer: str = STOP) -> RunState:
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    slice_run.answer(answer)
    slice_run.answer(answer, 1)
    return slice_run.carry(script).state


def test_a_run_whose_only_failure_is_the_owners_stop_is_stopped(slice_run: Slice) -> None:
    script = two_questions()
    assert stopped_run(slice_run, script) is RunState.INCOMPLETE
    run = slice_run.backend.records.run(slice_run.run_id)
    assert owner_stopped(slice_run.backend.records, run)


def test_a_stop_beside_a_task_that_failed_another_way_is_not_stopped(slice_run: Slice) -> None:
    assert stopped_run(slice_run, failed_other_way()) is RunState.FAILED
    states = slice_run.states()
    assert (states["api"], states["cli"]) == (TaskState.FAILED, TaskState.FAILED)
    run = slice_run.backend.records.run(slice_run.run_id)
    assert not owner_stopped(slice_run.backend.records, run)


def test_a_run_with_no_failed_task_is_not_stopped(slice_run: Slice) -> None:
    script = altered(api=GOOD.tasks["api"])
    assert slice_run.carry(script).state is RunState.PUBLISHING
    run = slice_run.backend.records.run(slice_run.run_id)
    assert not owner_stopped(slice_run.backend.records, run)


def test_a_run_that_failed_after_the_stop_for_another_reason_is_not_stopped(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = two_questions()
    slice_run.carry(script)
    slice_run.answer(STOP)
    monkeypatch.setattr(
        "relay_controller.session.Session.source_problems", lambda self: ["held-out file"]
    )
    run = slice_run.carry(script)
    assert run.state is RunState.FAILED
    assert not owner_stopped(slice_run.backend.records, run)


def test_a_store_error_while_deciding_is_not_stopped(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = two_questions()
    assert stopped_run(slice_run, script) is RunState.INCOMPLETE
    records = slice_run.backend.records
    run = records.run(slice_run.run_id)
    assert owner_stopped(records, run)

    def broken(*_: object) -> object:
        raise OSError("the store is down")

    monkeypatch.setattr(type(records), "tasks", broken)
    assert not owner_stopped(records, run)

"""A question takes its default when the owner has not answered in time, on both stores."""

from datetime import timedelta
from threading import Barrier, Thread

import pytest
from question_support import WRONG, Slice, Ticking, asking
from question_support import backend as backend
from slice_support import GOOD, altered

from relay_controller.defaults import DEFAULTED, take_defaults
from relay_controller.questions import ESCALATED_REPEAT, stuck_question
from relay_controller.scripted import Step
from relay_controller.worker import Answered
from relay_domain.events import ActorKind
from relay_domain.questions import STOP, TRY_AGAIN, AskedQuestion, Question, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend
from relay_store.errors import AlreadyAnsweredError
from repo_fixture import Repo

WAIT = 8
TEXT = "The check wants reach in the notes and the brief wants none. Which wins?"


def asks(kind: QuestionKind = QuestionKind.CONFLICT, default: str | None = "The brief") -> Step:
    question = AskedQuestion(
        kind=kind, text=TEXT, choices=("The check", "The brief"), default_choice=default
    )
    return Step(status=ResultStatus.BLOCKED, summary="they disagree", questions=(question,))


def script(step: Step):  # type: ignore[no-untyped-def]
    return altered(api=(step, *GOOD.tasks["api"]))


@pytest.fixture
def waiting(backend: Backend, repo: Repo) -> Slice:
    return Slice(backend, repo, Ticking(), wait_hours=WAIT)


def only(found: Slice) -> Question:
    (question,) = found.questions
    return question


def test_the_worker_names_a_default_and_it_is_stored_with_its_time(waiting: Slice) -> None:
    waiting.carry(script(asks()))
    question = only(waiting)
    assert question.default_choice == "The brief"
    assert question.default_at == question.asked_at + timedelta(hours=WAIT)
    assert question.choices[-1] == STOP


def test_nothing_is_answered_before_the_wait_has_passed(waiting: Slice) -> None:
    case = script(asks())
    waiting.carry(case)
    waiting.clock.wait(timedelta(hours=WAIT - 1))  # type: ignore[attr-defined]
    assert waiting.carry(case).state is RunState.NEEDS_INPUT
    assert only(waiting).pending


def test_the_default_is_taken_after_the_wait_and_the_task_goes_on(waiting: Slice) -> None:
    case = script(asks())
    waiting.carry(case)
    waiting.clock.wait(timedelta(hours=WAIT))  # type: ignore[attr-defined]
    run = waiting.carry(case)
    assert run.state is RunState.PUBLISHING
    answered = only(waiting)
    assert (answered.answer, answered.answered_by) == ("The brief", DEFAULTED)
    second = [a for a in waiting.seen if a.task.id == "api"][1]
    assert second.answers == (Answered(question=TEXT, answer="The brief"),)


def test_an_owner_answer_just_before_the_deadline_is_the_one_kept(waiting: Slice) -> None:
    case = script(asks())
    waiting.carry(case)
    asked = only(waiting)
    assert asked.default_at is not None
    waiting.clock.now = asked.default_at - timedelta(seconds=2)  # type: ignore[attr-defined]
    waiting.answer("The check")
    waiting.clock.wait(timedelta(hours=WAIT))  # type: ignore[attr-defined]
    run = waiting.carry(case)
    assert run.state is RunState.PUBLISHING
    kept = only(waiting)
    assert (kept.answer, kept.answered_by.kind, kept.version) == (  # type: ignore[union-attr]
        "The check",
        ActorKind.OWNER,
        1,
    )


def test_a_default_that_loses_to_a_stale_read_leaves_the_owners_answer(waiting: Slice) -> None:
    waiting.carry(script(asks()))
    stale = only(waiting)
    waiting.answer("The check")
    waiting.clock.wait(timedelta(hours=WAIT))  # type: ignore[attr-defined]
    done = take_defaults(waiting.backend.records, waiting.backend.evidence, [stale], waiting.clock)
    assert done == []
    assert only(waiting).answer == "The check"
    with pytest.raises(AlreadyAnsweredError):
        waiting.backend.records.answer_question(stale, "The brief", DEFAULTED, waiting.clock())


def test_two_controllers_racing_leave_one_answer(waiting: Slice) -> None:
    waiting.carry(script(asks()))
    stale = only(waiting)
    waiting.clock.wait(timedelta(hours=WAIT))  # type: ignore[attr-defined]
    gate, results = Barrier(2), []

    def race() -> None:
        gate.wait()
        results.append(
            take_defaults(waiting.backend.records, waiting.backend.evidence, [stale], waiting.clock)
        )

    threads = [Thread(target=race) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(len(found) for found in results) == [0, 1]
    assert (only(waiting).answer, only(waiting).version) == ("The brief", 1)


def test_a_restart_in_between_keeps_the_deadline_and_answers_once(waiting: Slice) -> None:
    case = script(asks())
    waiting.carry(case)
    restarted = Slice.__new__(Slice)
    restarted.__dict__.update(waiting.__dict__)
    restarted.clock = Ticking()
    restarted.clock.now = only(waiting).asked_at + timedelta(hours=WAIT - 1)
    assert restarted.carry(case).state is RunState.NEEDS_INPUT
    restarted.clock.wait(timedelta(hours=2))
    assert restarted.carry(case).state is RunState.PUBLISHING
    version = only(restarted).version
    events = len(restarted.backend.records.events(restarted.run_id))
    restarted.carry(case)
    assert (only(restarted).version, len(restarted.backend.records.events(restarted.run_id))) == (
        version,
        events,
    )


def test_a_scope_question_is_stored_without_a_default_and_never_answered(waiting: Slice) -> None:
    case = script(asks(QuestionKind.SCOPE))
    waiting.carry(case)
    assert only(waiting).default_choice is None
    waiting.clock.wait(timedelta(hours=10 * WAIT))  # type: ignore[attr-defined]
    assert waiting.carry(case).state is RunState.NEEDS_INPUT
    assert only(waiting).pending


def test_a_default_that_is_stop_is_dropped(waiting: Slice) -> None:
    waiting.carry(script(asks(default=STOP)))
    assert only(waiting).default_choice is None


def test_without_a_wait_in_the_spec_no_question_takes_a_default(
    backend: Backend, repo: Repo
) -> None:
    plain = Slice(backend, repo, Ticking())
    case = script(asks())
    plain.carry(case)
    assert only(plain).default_choice is None
    plain.clock.wait(timedelta(hours=1000))  # type: ignore[attr-defined]
    assert plain.carry(case).state is RunState.NEEDS_INPUT


def test_a_stuck_task_takes_try_again_after_the_wait(waiting: Slice) -> None:
    case = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    assert waiting.carry(case).state is RunState.NEEDS_INPUT
    question = only(waiting)
    assert (question.kind, question.default_choice) == (QuestionKind.STUCK, TRY_AGAIN)
    waiting.clock.wait(timedelta(hours=WAIT))  # type: ignore[attr-defined]
    assert waiting.carry(case).state is RunState.PUBLISHING
    assert only(waiting).answer == TRY_AGAIN


def test_a_blocked_task_never_takes_a_default(waiting: Slice) -> None:
    waiting.carry(asking())
    assert waiting.states()["api"] is TaskState.BLOCKED
    assert only(waiting).default_choice is None


@pytest.mark.parametrize(
    ("note", "defaults"),
    [
        ("", True),
        (ESCALATED_REPEAT, False),
        ("The money set aside for stronger models is used up.", False),
    ],
    ids=["no note", "escalated repeat", "pool short"],
)
def test_a_stuck_question_with_a_note_leaves_the_decision_to_the_owner(
    waiting: Slice, note: str, defaults: bool
) -> None:
    waiting.carry(altered(api=(WRONG, WRONG, *GOOD.tasks["api"])))
    records = waiting.backend.records
    (task,) = [t for t in records.tasks(waiting.run_id) if t.task_id == "api"]
    first, second = records.attempts(waiting.run_id, "api")[:2]
    asked = stuck_question(task, first, second, [], waiting.clock(), note, timedelta(hours=WAIT))
    assert (asked.default_choice == TRY_AGAIN) is defaults
    assert (asked.default_at is not None) is defaults

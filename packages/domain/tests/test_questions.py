from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from relay_domain.events import Actor, ActorKind
from relay_domain.questions import (
    CANCEL_RUN,
    LEGACY_DROP,
    MAX_CHOICES,
    STOP,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    QuestionState,
    about_run,
    cancels,
    drops,
    question_id,
    raised,
    typed_answer,
    with_stop,
    without_stop,
)
from relay_domain.results import TaskResult

AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
RUN = "0194f5a0-0000-7000-8000-000000000001"
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def asked(**changes: object) -> AskedQuestion:
    fields = {"kind": QuestionKind.CONFLICT, "text": "The check wants A; the brief wants B."}
    return AskedQuestion.model_validate({**fields, **changes})


def stored() -> Question:
    return raised(
        asked(choices=("A", "B")),
        run_id=RUN,
        task_id="api",
        attempt_id="api-2",
        number=2,
        position=1,
        asked_by=Asker.WORKER,
        at=AT,
    )


def test_a_raised_question_is_pending_with_an_id_from_its_attempt() -> None:
    question = stored()
    assert question.question_id == question_id("api", 2, 1) == "api-2-1"
    assert (question.state, question.version, question.answer) == (QuestionState.PENDING, 0, None)
    assert question.pending


def test_choices_are_at_most_six_short_labels() -> None:
    assert len(asked(choices=tuple("abcdef")).choices) == 6
    for bad in (tuple("abcdefg"), ("",), ("x" * 81,)):
        with pytest.raises(ValidationError):
            asked(choices=bad)


def test_the_text_is_not_empty() -> None:
    with pytest.raises(ValidationError):
        asked(text="")


def test_an_answered_question_carries_its_answer_who_and_when() -> None:
    fields = stored().model_dump()
    answered = Question.model_validate(
        {**fields, "state": "answered", "answer": "B", "answered_by": OWNER, "answered_at": AT}
    )
    assert not answered.pending
    for partial in ({"state": "answered"}, {"answer": "B"}, {"state": "answered", "answer": "B"}):
        with pytest.raises(ValidationError):
            Question.model_validate({**fields, **partial})


def test_an_answer_is_at_most_2000_characters() -> None:
    fields = stored().model_dump()
    done = {"state": "answered", "answered_by": OWNER, "answered_at": AT}
    Question.model_validate({**fields, **done, "answer": "x" * 2000})
    with pytest.raises(ValidationError):
        Question.model_validate({**fields, **done, "answer": "x" * 2001})


def test_a_stored_result_without_questions_still_loads() -> None:
    result = TaskResult.model_validate(
        {
            "status": "failed",
            "summary": "gave up",
            "candidate_commit": None,
            "artifacts": [],
            "checks_claimed": [],
            "uncertainties": [],
            "proposed_decisions": [],
            "next_context": "",
        }
    )
    assert result.questions == ()


def answered_by(asked_by: Asker, answer: str) -> Question:
    held = raised(
        asked(choices=("Try again", STOP)),
        run_id=RUN,
        task_id="api",
        attempt_id="api-2",
        number=2,
        position=1,
        asked_by=asked_by,
        at=AT,
    )
    return Question.model_validate(
        {
            **held.model_dump(),
            "state": "answered",
            "answer": answer,
            "answered_by": OWNER,
            "answered_at": AT,
            "version": 1,
        }
    )


@pytest.mark.parametrize(
    ("asked_by", "answer", "drops_it"),
    [
        (Asker.CONTROLLER, STOP, True),
        (Asker.WORKER, STOP, True),
        (Asker.CONTROLLER, LEGACY_DROP, True),
        (Asker.WORKER, LEGACY_DROP, False),
        *[
            (by, near, False)
            for by in Asker
            for near in (STOP.lower(), STOP.upper(), STOP + " ", " " + STOP, "stop it", "Try again")
        ],
    ],
)
def test_only_the_exact_label_drops_the_task_and_the_old_one_only_on_the_controllers_question(
    asked_by: Asker, answer: str, drops_it: bool
) -> None:
    assert drops(answered_by(asked_by, answer)) is drops_it


@pytest.mark.parametrize(
    ("offered", "stored_as"),
    [
        ((), (STOP,)),
        (("A", "B"), ("A", "B", STOP)),
        ((STOP, "A"), ("A", STOP)),
        (("A", " stop THIS task ", "B"), ("A", "B", STOP)),
        (("A", "Cancel this task"), ("A", "Cancel this task", STOP)),
    ],
)
def test_the_stop_choice_appears_once_and_last(
    offered: tuple[str, ...], stored_as: tuple[str, ...]
) -> None:
    assert with_stop(offered) == stored_as


def test_a_question_at_the_most_choices_a_worker_may_offer_still_holds_the_stop_choice() -> None:
    labels = tuple(f"Choice {n}" for n in range(MAX_CHOICES))
    held = stored().model_copy(update={"choices": with_stop(labels)})
    assert Question.model_validate(held.model_dump()).choices[-1] == STOP
    with pytest.raises(ValidationError):
        asked(choices=with_stop(labels))


def test_a_pending_question_drops_nothing() -> None:
    assert drops(stored().model_copy(update={"asked_by": Asker.CONTROLLER})) is False


def test_a_copy_with_a_non_breaking_space_is_removed_and_a_look_alike_stays() -> None:
    assert with_stop(("A", "\u00a0Stop this task\u00a0")) == ("A", STOP)
    assert with_stop(("Stop this task!", "A")) == ("Stop this task!", "A", STOP)
    assert without_stop(("Stop  this task", STOP)) == ("Stop  this task",)


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("stop this task ", STOP),
        ("STOP THIS TASK\n", STOP),
        ("\u00a0Stop this task", STOP),
        (STOP, STOP),
        ("Please stop this task", "Please stop this task"),
        ("stop this task.", "stop this task."),
        ("Drop the task", "Drop the task"),
    ],
)
def test_a_typed_stop_is_sent_as_the_exact_label_and_nothing_else_changes(
    typed: str, sent: str
) -> None:
    assert typed_answer(typed) == sent


@pytest.mark.parametrize(
    ("answer", "cancelling"),
    [(CANCEL_RUN, True), (" cancel THE run ", True), (STOP, True), ("Try again", False)],
)
def test_a_question_about_the_run_is_cancelled_by_its_own_choice_or_the_stop_one(
    answer: str, cancelling: bool
) -> None:
    about = stored().model_copy(
        update={"asked_by": Asker.CONTROLLER, "choices": ("Try again", CANCEL_RUN)}
    )
    assert about_run(about)
    assert cancels(
        about.model_copy(update={"answer": answer, "state": QuestionState.ANSWERED})
    ) is (cancelling)


def test_a_workers_question_never_cancels_the_run() -> None:
    asked_by_worker = stored().model_copy(
        update={"choices": (CANCEL_RUN, "B"), "answer": CANCEL_RUN}
    )
    assert not about_run(asked_by_worker)
    assert not cancels(asked_by_worker)

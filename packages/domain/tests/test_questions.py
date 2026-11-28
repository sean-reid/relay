from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from relay_domain.events import Actor, ActorKind
from relay_domain.questions import (
    DROP,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    QuestionState,
    drops,
    question_id,
    raised,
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
        asked(choices=("Try again", DROP)),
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
        (Asker.CONTROLLER, DROP, True),
        (Asker.WORKER, DROP, False),
        (Asker.CONTROLLER, DROP.lower(), False),
        (Asker.CONTROLLER, DROP.upper(), False),
        (Asker.CONTROLLER, DROP + " ", False),
        (Asker.CONTROLLER, " " + DROP, False),
        (Asker.CONTROLLER, "drop it", False),
        (Asker.CONTROLLER, "Try again", False),
    ],
)
def test_only_the_exact_label_on_a_controller_question_drops_the_task(
    asked_by: Asker, answer: str, drops_it: bool
) -> None:
    assert drops(answered_by(asked_by, answer)) is drops_it


def test_a_pending_question_drops_nothing() -> None:
    assert drops(stored().model_copy(update={"asked_by": Asker.CONTROLLER})) is False

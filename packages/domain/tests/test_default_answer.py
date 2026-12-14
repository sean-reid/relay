from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from relay_domain.events import Actor, ActorKind
from relay_domain.questions import (
    RUN_PLAN,
    STOP,
    TRY_AGAIN,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    default_due,
    next_default,
    raised,
)

ASKED = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
WAIT = timedelta(hours=8)
K = QuestionKind


def make(
    kind: QuestionKind = K.CONFLICT,
    choices: tuple[str, ...] = ("Keep it", "Drop it"),
    default: str | None = "Keep it",
    by: Asker = Asker.WORKER,
    after: timedelta | None = WAIT,
) -> Question:
    return raised(
        AskedQuestion(kind=kind, text="Which?", choices=choices, default_choice=default),
        run_id="run-12345678",
        task_id="api",
        attempt_id="api-1",
        number=1,
        position=1,
        asked_by=by,
        at=ASKED,
        default_after=after,
    )


def test_a_worker_default_is_stored_with_the_time_it_applies() -> None:
    question = make()
    assert question.default_choice == "Keep it"
    assert question.default_at == ASKED + WAIT
    assert question.schema_version == "1.1"


def test_a_question_without_a_default_keeps_the_first_version_and_leaves_the_fields_out() -> None:
    question = make(default=None)
    assert question.schema_version == "1.0"
    assert "default_choice" not in question.model_dump(mode="json")
    assert "default_at" not in question.model_dump(mode="json")
    assert make(after=None).default_choice is None


@pytest.mark.parametrize(
    "question",
    [
        make(kind=K.SCOPE),
        make(kind=K.BUDGET),
        make(choices=(RUN_PLAN, "Run the task as written"), default=RUN_PLAN, kind=K.OTHER),
        make(choices=("Keep it", STOP), default=STOP),
        make(choices=(STOP,), default=STOP),
        make(default="Something else"),
        make(kind=K.STUCK),
    ],
)
def test_a_question_that_may_not_take_a_default_is_stored_without_one(question: Question) -> None:
    assert question.default_choice is None
    assert question.default_at is None
    assert not default_due(question, ASKED + 10 * WAIT)


def test_the_controllers_try_again_may_be_the_default_of_a_stuck_task() -> None:
    question = make(K.STUCK, (TRY_AGAIN, STOP), TRY_AGAIN, Asker.CONTROLLER)
    assert question.default_choice == TRY_AGAIN


def test_a_default_is_due_once_the_wait_has_passed_and_only_while_pending() -> None:
    question = make()
    assert not default_due(question, ASKED + WAIT - timedelta(seconds=1))
    assert default_due(question, ASKED + WAIT)
    answered = Question.model_validate(
        {
            **question.model_dump(),
            "state": "answered",
            "answer": "Drop it",
            "answered_by": Actor(kind=ActorKind.OWNER, id="owner"),
            "answered_at": ASKED + timedelta(hours=1),
            "version": 1,
        }
    )
    assert not default_due(answered, ASKED + 2 * WAIT)


def test_the_next_default_is_the_earliest_of_the_questions_that_take_one() -> None:
    soon, late = make(), make(after=2 * WAIT)
    assert next_default([late, make(default=None), soon]) == ASKED + WAIT
    assert next_default([make(default=None)]) is None


def test_a_default_is_both_halves_and_one_of_the_choices() -> None:
    data = make().model_dump()
    for edit in (
        {"default_at": None},
        {"default_choice": None},
        {"default_choice": "Else"},
        {"default_choice": STOP, "choices": ("Keep it", STOP)},
        {"schema_version": "1.0"},
    ):
        with pytest.raises(ValidationError):
            Question.model_validate({**data, **edit})
    with pytest.raises(ValidationError):
        Question.model_validate({**make(default=None).model_dump(), "schema_version": "1.1"})

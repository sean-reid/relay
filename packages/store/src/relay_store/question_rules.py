"""What both stores decide the same way about questions: answering and listing position."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from relay_domain.events import Actor, StaleVersionError
from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.questions import QUESTION_ID_PATTERN, Question, QuestionState
from relay_store.errors import AlreadyAnsweredError, InvalidCursorError, UnknownQuestionError

PENDING_PARTITION = "QUESTIONS"
QUESTION_ID = re.compile(QUESTION_ID_PATTERN)
MAX_ASKED = 99
_POSITION = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z#(?P<run>"
    + RUN_ID_PATTERN[1:-1]
    + r")#(?P<question>"
    + QUESTION_ID_PATTERN[1:-1]
    + ")"
)


def one_run(questions: Sequence[Question]) -> str:
    """The run the questions of one `ask` belong to. Questions of two runs, or more than
    `MAX_ASKED` of them, are refused."""
    run_id = questions[0].run_id
    if any(question.run_id != run_id for question in questions):
        raise ValueError("one call asks the questions of one run")
    if len(questions) > MAX_ASKED:
        raise ValueError(f"one call asks at most {MAX_ASKED} questions")
    return run_id


def position(question: Question) -> str:
    """Where a question sits among the pending ones: when it was asked, its run, its id."""
    stamp = question.asked_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{stamp}#{question.run_id}#{question.question_id}"


def position_ids(key: str) -> tuple[str, str]:
    """The run id and question id a position names. A position that is not one raises."""
    found = _POSITION.fullmatch(key)
    if found is None:
        raise InvalidCursorError("the cursor is not one this store gave out")
    return found["run"], found["question"]


def answered(
    held: Question | None, seen: Question, answer: str, actor: Actor, at: datetime
) -> Question:
    """`seen`, the question the caller read, as answered, if `held` is still it and pending."""
    if held is None:
        raise UnknownQuestionError(f"no question {seen.question_id} in run {seen.run_id}")
    if held.state is not QuestionState.PENDING:
        raise AlreadyAnsweredError(f"question {held.question_id} was already answered")
    if held.version != seen.version:
        raise StaleVersionError(seen.version, held.version)
    return Question.model_validate(
        {
            **held.model_dump(),
            "state": QuestionState.ANSWERED,
            "answer": answer,
            "answered_by": actor,
            "answered_at": at,
            "version": held.version + 1,
        }
    )

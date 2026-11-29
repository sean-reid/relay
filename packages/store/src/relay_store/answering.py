"""Answering a question, the way the command line and the API both do it."""

from dataclasses import dataclass
from datetime import datetime

from relay_domain.events import Actor
from relay_domain.questions import MAX_ANSWER, Question, drops
from relay_store.errors import AlreadyAnsweredError, UnknownQuestionError
from relay_store.evidence import EvidenceStore
from relay_store.records import Records
from relay_store.summary import refresh


class BadAnswerError(ValueError):
    """The text cannot be an answer; nothing was stored."""


@dataclass(frozen=True)
class Answered:
    """The stored answer, whether it fails the task, and why the summary was not refreshed."""

    question: Question
    drops: bool
    problem: str | None


def checked(text: str) -> str:
    """`text` if it can be an answer: not blank, and at most `MAX_ANSWER` characters."""
    if not text.strip():
        raise BadAnswerError("the answer is empty")
    if len(text) > MAX_ANSWER:
        raise BadAnswerError(f"the answer is {len(text)} characters; the limit is {MAX_ANSWER}")
    return text


def find(records: Records, run_id: str, question_id: str) -> Question:
    """The pending question of the run. Raises UnknownQuestionError or AlreadyAnsweredError."""
    found = records.question(run_id, question_id)
    if found is None:
        raise UnknownQuestionError(f"run {run_id} has no question {question_id}")
    if not found.pending:
        raise AlreadyAnsweredError(f"question {question_id} was already answered")
    return found


def record(
    records: Records,
    evidence: EvidenceStore,
    seen: Question,
    text: str,
    actor: Actor,
    at: datetime,
) -> Answered:
    """Store the answer to `seen`, the question as the caller read it, then refresh the summary.

    A summary that cannot be refreshed does not undo the answer; `problem` names why.
    """
    done = records.answer_question(seen, checked(text), actor, at)
    return Answered(done, drops(done), refresh(records, evidence, done.run_id))

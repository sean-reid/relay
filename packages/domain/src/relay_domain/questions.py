"""What a worker or the controller asks the owner, and what the owner answers."""

import unicodedata
from collections.abc import Iterable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from relay_domain.base import Contract, known_version
from relay_domain.events import Actor, UtcDatetime
from relay_domain.identifiers import RunId, Slug

MAX_CHOICES = 6
MAX_STORED_CHOICES = MAX_CHOICES + 1
MAX_QUESTIONS = 10
MAX_ANSWER = 2000
MAX_TEXT = 4000
Choice = Annotated[str, StringConstraints(min_length=1, max_length=80)]
TRY_AGAIN = "Try again"
STOP = "Stop this task"
LEGACY_DROP = "Drop the task"
RUN_PLAN = "Run the plan"
RUN_AS_WRITTEN = "Run the task as written"
ACCEPT_AS_IS = "Accept it as it is"
CANCEL_RUN = "Cancel the run"
ABOUT_RUN_SUFFIX = "-combined"
QUESTION_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,79}$"
QuestionId = Annotated[str, StringConstraints(pattern=QUESTION_ID_PATTERN)]


class QuestionKind(StrEnum):
    CONFLICT = "conflict"
    SCOPE = "scope"
    DEPENDENCY = "dependency"
    BUDGET = "budget"
    STUCK = "stuck"
    OTHER = "other"


class QuestionState(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"


class Asker(StrEnum):
    WORKER = "worker"
    CONTROLLER = "controller"


class AskedQuestion(Contract):
    """A question as the worker writes it: text the owner can answer without opening the code."""

    kind: QuestionKind
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    choices: tuple[Choice, ...] = Field(
        default=(),
        max_length=MAX_CHOICES,
        description=(
            "One entry for each alternative the question offers, a short label of at most 80 "
            "characters. The text says what each one leads to, one per line, starting with the "
            "same label. Alternatives are never left only in the text."
        ),
    )
    default_choice: Choice | None = Field(
        default=None,
        description=(
            "The choice you would take if the owner does not answer in time, copied exactly "
            "from choices. Leave it out when no choice is safe to take unasked."
        ),
    )


class Question(Contract):
    """A question of one run, from the attempt that asked it, until the owner answers.

    `question_id` is the task, the attempt number, and the position in that attempt, so it is
    unique in the run and the same attempt always derives the same ones.
    """

    schema_version: Literal["1.0", "1.1"]
    question_id: QuestionId
    run_id: RunId
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    kind: QuestionKind
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    choices: tuple[Choice, ...] = Field(default=(), max_length=MAX_STORED_CHOICES)
    asked_by: Asker
    asked_at: UtcDatetime
    default_choice: Choice | None = None
    default_at: UtcDatetime | None = None
    state: QuestionState = QuestionState.PENDING
    answer: str | None = Field(default=None, min_length=1, max_length=MAX_ANSWER)
    answered_by: Actor | None = None
    answered_at: UtcDatetime | None = None
    version: int = Field(default=0, ge=0)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return known_version(value, ("1.0", "1.1"))

    @model_serializer(mode="wrap")
    def _omit_no_default(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A question without a default serializes as it did before the fields existed."""
        data: dict[str, Any] = handler(self)
        for name in ("default_choice", "default_at"):
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def _default_together(self) -> Self:
        given = (self.default_choice, self.default_at)
        if any(item is not None for item in given) != all(item is not None for item in given):
            raise ValueError("a default carries its choice and the time it applies")
        if (self.default_choice is not None) != (self.schema_version == "1.1"):
            raise ValueError("a question with a default is schema_version 1.1, and only one")
        if self.default_choice is not None and (
            self.default_choice not in self.choices or is_stop(self.default_choice)
        ):
            raise ValueError("the default is one of the choices and is not to stop the task")
        return self

    @model_validator(mode="after")
    def _answered_together(self) -> Self:
        given = (self.answer, self.answered_by, self.answered_at)
        if (self.state is QuestionState.ANSWERED) != all(item is not None for item in given):
            raise ValueError("an answered question carries its answer, who gave it, and when")
        if self.state is QuestionState.PENDING and any(item is not None for item in given):
            raise ValueError("a pending question has no answer")
        return self

    @property
    def pending(self) -> bool:
        return self.state is QuestionState.PENDING


def drops(question: Question) -> bool:
    """Whether the owner answered with exactly the choice that stops the task, or, for a question
    of the controller's, with the label it carried before `STOP`."""
    if question.state is not QuestionState.ANSWERED:
        return False
    return question.answer == STOP or (
        question.asked_by is Asker.CONTROLLER and question.answer == LEGACY_DROP
    )


def about_run(question: Question) -> bool:
    """Whether the controller asked about the run as a whole. It is filed under a task, and
    that task is not blocked by it."""
    return question.asked_by is Asker.CONTROLLER and CANCEL_RUN in question.choices


def cancels(question: Question) -> bool:
    """Whether the owner's answer to a question about the run cancels it."""
    if not about_run(question) or question.answer is None:
        return False
    return drops(question) or question.answer.strip().casefold() == CANCEL_RUN.casefold()


def is_stop(text: str) -> bool:
    """Whether `text` is `STOP` apart from case and surrounding whitespace."""
    return text.strip().casefold() == STOP.casefold()


def without_stop(choices: tuple[str, ...]) -> tuple[str, ...]:
    """The choices that are not a copy of `STOP`."""
    return tuple(choice for choice in choices if not is_stop(choice))


def with_stop(choices: tuple[str, ...]) -> tuple[str, ...]:
    """The choices with any copy of `STOP` removed and `STOP` added last."""
    return (*without_stop(choices), STOP)


def typed_answer(text: str) -> str:
    """What an owner's typed answer is sent as: `STOP` when it is that apart from case and
    surrounding whitespace, else the text as given."""
    return STOP if is_stop(text) else text


def question_id(task_id: str, number: int, position: int) -> str:
    return f"{task_id}-{number}-{position}"


def raised(
    asked: AskedQuestion,
    *,
    run_id: str,
    task_id: str,
    attempt_id: str,
    number: int,
    position: int,
    asked_by: Asker,
    at: UtcDatetime,
    default_after: timedelta | None = None,
) -> Question:
    """The stored question for the `position`th (from 1) question an attempt asked.

    When the asker named a default among the choices and the question may be answered from a
    link, the default applies `default_after` from `at`."""
    plain = Question(
        schema_version="1.0",
        question_id=question_id(task_id, number, position),
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        kind=asked.kind,
        text=asked.text,
        choices=asked.choices,
        asked_by=asked_by,
        asked_at=at,
    )
    default = asked.default_choice
    if default is None or default_after is None or default not in without_stop(asked.choices):
        return plain
    wait = {"schema_version": "1.1", "default_choice": default, "default_at": at + default_after}
    chosen = Question.model_validate({**plain.model_dump(), **wait})
    return chosen if link_answerable(chosen) else plain


_LINK_WORKER_KINDS = frozenset({QuestionKind.CONFLICT, QuestionKind.DEPENDENCY, QuestionKind.OTHER})
_LINK_CONTROLLER_KINDS = frozenset({QuestionKind.STUCK, QuestionKind.OTHER})


def _plain(label: str) -> str:
    """`label` as a reader sees it: compatibility-folded, without format characters, one space
    between words, and lower case."""
    folded = unicodedata.normalize("NFKC", label)
    shown = "".join(c for c in folded if unicodedata.category(c) != "Cf")
    return " ".join(shown.split()).casefold()


_RESERVED = frozenset(
    _plain(label) for label in (RUN_PLAN, RUN_AS_WRITTEN, ACCEPT_AS_IS, LEGACY_DROP)
)


def link_answerable(question: Question) -> bool:
    """Whether a notification's link may answer `question`.

    A worker's conflict, dependency or other question with a choice of its own, and the
    controller's "Try again" on a stuck or blocked task, which spends one attempt inside the
    approved ceiling. Scope and budget questions, the split plan, and any question with no choice
    but `STOP` need the dashboard.
    """
    real = without_stop(question.choices)
    if not real:
        return False
    if question.asked_by is Asker.CONTROLLER:
        return question.kind in _LINK_CONTROLLER_KINDS and set(real) == {TRY_AGAIN}
    return question.kind in _LINK_WORKER_KINDS and not any(
        _plain(choice) in _RESERVED for choice in real
    )


def defaulting(question: Question) -> bool:
    """Whether `question` is pending and names a default that may be taken unasked. It reuses
    `link_answerable`, so a question that needs the dashboard never takes a default."""
    return (
        question.pending
        and question.default_choice is not None
        and question.default_at is not None
        and link_answerable(question)
    )


def default_due(question: Question, now: datetime) -> bool:
    """Whether the wait for the owner has passed on a question that takes a default."""
    return defaulting(question) and question.default_at is not None and now >= question.default_at


def next_default(questions: Iterable[Question]) -> datetime | None:
    """The earliest time any of `questions` takes its default, None when none will."""
    times = [q.default_at for q in questions if defaulting(q) and q.default_at is not None]
    return min(times, default=None)

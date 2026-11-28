"""The questions the controller writes itself, and whether a run with questions can be worked."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from relay_controller import feedback
from relay_controller.session import CARRIED
from relay_domain.questions import (
    DROP,
    TRY_AGAIN,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    raised,
)
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.records import Records

LISTED_IDS = 20
UNCERTAINTIES = 5
UNCERTAINTY_CHARS = 300
TEXT_LIMIT = 4000
DROP_NOTE = (
    f'Choose "{DROP}" exactly to fail the task; any other answer is passed to the next attempt.'
)


@dataclass(frozen=True)
class Workability:
    """Whether the controller can do anything with a run now.

    `waiting` holds the pending questions of its blocked tasks, `resumable` the blocked tasks
    whose questions are all answered, and `damaged` the (task, question id) of stored
    questions of blocked tasks that do not load. A blocked task with one is never resumable.
    """

    workable: bool
    waiting: tuple[Question, ...] = ()
    resumable: tuple[str, ...] = ()
    damaged: tuple[tuple[str, str], ...] = ()


def _task_of(question_id: str) -> str:
    return question_id.rsplit("-", 2)[0]


def resumable_tasks(
    records: Records, run_id: str
) -> tuple[tuple[Question, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    """The pending questions of the blocked tasks, the blocked tasks with every question
    answered, and the damaged questions of blocked tasks."""
    blocked = {task.task_id for task in records.tasks(run_id) if task.state is TaskState.BLOCKED}
    asked = [q for q in records.questions(run_id) if q.task_id in blocked]
    damaged = tuple(
        (_task_of(question_id), question_id)
        for question_id in records.damaged_questions(run_id)
        if _task_of(question_id) in blocked
    )
    waiting = tuple(question for question in asked if question.pending)
    stalled = {question.task_id for question in waiting} | {task for task, _ in damaged}
    return waiting, tuple(sorted({q.task_id for q in asked} - stalled)), damaged


def workability(records: Records, run: RunRecord) -> Workability:
    if run.state in CARRIED:
        return Workability(True)
    if run.state is not RunState.NEEDS_INPUT:
        return Workability(False)
    waiting, resumable, damaged = resumable_tasks(records, run.run_id)
    held = any(task.state is TaskState.READY for task in records.tasks(run.run_id))
    return Workability(bool(resumable) or held, waiting, resumable, damaged)


def workable(records: Records, run_id: str) -> bool:
    """Whether running the controller or the worker on the run would move it."""
    return workability(records, records.run(run_id)).workable


def waiting_lines(found: Workability, run_id: str) -> list[str]:
    """One line per pending or damaged question, naming ids and tasks, never the text."""
    waiting = [f"waiting  {q.question_id}  task {q.task_id}" for q in found.waiting]
    damaged = [
        f"damaged  run {run_id}  task {task}  question {question_id}"
        for task, question_id in found.damaged
    ]
    return waiting + damaged


def _clip(text: str, limit: int = TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def controller_question(
    task_id: str,
    number: int,
    run_id: str,
    held: Sequence[Question],
    body: str,
    kind: QuestionKind,
    choices: tuple[str, ...],
    at: datetime,
    attempt_id: str | None = None,
    tail: str = "",
) -> Question:
    """A question of the controller's about attempt `number`, after the ones the task has.

    `body` is cut to what the text limit leaves after `tail`, which is always kept whole: it
    holds what tells the owner how to answer.
    """
    text = _clip(body, TEXT_LIMIT - len(tail) - 1) + "\n" + tail if tail else _clip(body)
    attempt = attempt_id or f"{task_id}-{number}"
    position = sum(
        question.attempt_id == attempt for question in held if question.task_id == task_id
    )
    return raised(
        AskedQuestion(kind=kind, text=text, choices=choices),
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt,
        number=number,
        position=position + 1,
        asked_by=Asker.CONTROLLER,
        at=at,
    )


def blocked_question(
    record: TaskRecord, detail: str, held: Sequence[Question], at: datetime
) -> Question:
    """The question for a task blocked by something no worker asked about."""
    body = f"Task {record.task_id} is blocked: {detail or 'no reason was recorded'}"
    return controller_question(
        record.task_id,
        record.attempts,
        record.run_id,
        held,
        body,
        QuestionKind.OTHER,
        (TRY_AGAIN, DROP),
        at,
        tail=DROP_NOTE,
    )


def _raise(
    attempt: AttemptRecord, asked: AskedQuestion, position: int, by: Asker, at: datetime
) -> Question:
    return raised(
        asked,
        run_id=attempt.run_id,
        task_id=attempt.task_id,
        attempt_id=attempt.attempt_id,
        number=attempt.number,
        position=position,
        asked_by=by,
        at=at,
    )


def owner_questions(attempt: AttemptRecord, at: datetime) -> list[Question]:
    """The questions an attempt that stopped for the owner leaves.

    The worker's own when it asked any; otherwise one for each decision it proposed that needs
    the owner, or one from its summary.
    """
    result = attempt.result
    assert result is not None
    if result.questions:
        return [
            _raise(attempt, asked, place, Asker.WORKER, at)
            for place, asked in enumerate(result.questions, 1)
        ]
    found = [
        AskedQuestion(
            kind=QuestionKind.BUDGET if decision.changes_budget else QuestionKind.SCOPE,
            text=_clip(
                f"The worker proposes: {decision.summary}\nIts reason: {decision.rationale}"
            ),
            choices=("Approve", "Decline"),
        )
        for decision in result.proposed_decisions
        if decision.changes_scope or decision.changes_theorem_meaning or decision.changes_budget
    ] or [AskedQuestion(kind=QuestionKind.OTHER, text=_clip(result.summary))]
    return [
        _raise(attempt, asked, place, Asker.CONTROLLER, at) for place, asked in enumerate(found, 1)
    ]


def _listed(items: list[str], limit: int) -> list[str]:
    shown = [f"- {item}" for item in items[:limit]]
    if len(items) > limit:
        shown.append(f"and {len(items) - limit} more")
    return shown


def stuck_question(
    record: TaskRecord,
    earlier: AttemptRecord,
    latest: AttemptRecord,
    held: Sequence[Question],
    at: datetime,
) -> Question:
    """Attempt `latest` failed what `earlier` did, line for line: ask instead of trying again."""
    entries = feedback.failures(latest)
    checks = list(dict.fromkeys(entry.check_id for entry in entries))
    lines = list(
        dict.fromkeys(
            feedback.clip(line, feedback.FEEDBACK_LINE_CHARS) for e in entries for line in e.lines
        )
    )
    parts = [
        f"Attempt {latest.number} of task {record.task_id} failed the same checks as attempt "
        f"{earlier.number}, with the same feedback.",
        "Failing checks:\n" + "\n".join(_listed(checks, LISTED_IDS)),
        "Failing ids:\n" + "\n".join(_listed(lines, LISTED_IDS)),
    ]
    reported = [
        feedback.clip(item, UNCERTAINTY_CHARS)
        for item in (latest.result.uncertainties if latest.result else ())
    ]
    if reported:
        shown = "\n".join(_listed(reported, UNCERTAINTIES))
        parts.append("The worker reported these uncertainties:\n" + shown)
    return controller_question(
        record.task_id,
        latest.number,
        record.run_id,
        held,
        "\n".join(parts),
        QuestionKind.STUCK,
        (TRY_AGAIN, DROP),
        at,
        latest.attempt_id,
        tail=f"Try again, or drop the task?\n{DROP_NOTE}",
    )


def heal(records: Records, run: RunRecord, at: datetime) -> None:
    """Give a blocked task of a waiting run a question if it has none, so it can be answered.

    A task whose question is stored but damaged is left alone; it is reported, not replaced."""
    asked = {question.task_id for question in records.questions(run.run_id)}
    asked |= {_task_of(question_id) for question_id in records.damaged_questions(run.run_id)}
    found = [
        blocked_question(task, task.blocker, [], at)
        for task in records.tasks(run.run_id)
        if task.state is TaskState.BLOCKED and task.task_id not in asked
    ]
    if found:
        records.ask(found)

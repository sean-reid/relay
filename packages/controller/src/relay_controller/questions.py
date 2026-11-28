"""The questions the controller writes itself, and whether a run with questions can be worked."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from relay_controller import feedback
from relay_controller.session import CARRIED
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.records import Records

TRY_AGAIN = "Try again"
DROP = "Drop the task"
LISTED_IDS = 20
TEXT_LIMIT = 4000


@dataclass(frozen=True)
class Workability:
    """Whether the controller can do anything with a run now.

    `waiting` holds the pending questions of its blocked tasks; `resumable` the blocked tasks
    whose questions are all answered.
    """

    workable: bool
    waiting: tuple[Question, ...] = ()
    resumable: tuple[str, ...] = ()


def workability(records: Records, run: RunRecord) -> Workability:
    if run.state in CARRIED:
        return Workability(True)
    if run.state is not RunState.NEEDS_INPUT:
        return Workability(False)
    blocked = {
        task.task_id for task in records.tasks(run.run_id) if task.state is TaskState.BLOCKED
    }
    asked = [q for q in records.questions(run.run_id) if q.task_id in blocked]
    waiting = tuple(question for question in asked if question.pending)
    stalled = {question.task_id for question in waiting}
    resumable = tuple(sorted({q.task_id for q in asked} - stalled))
    return Workability(bool(resumable), waiting, resumable)


def workable(records: Records, run_id: str) -> bool:
    """Whether running the controller or the worker on the run would move it."""
    return workability(records, records.run(run_id)).workable


def waiting_lines(waiting: Sequence[Question]) -> list[str]:
    """One line per pending question, naming its id and task and nothing the question says."""
    return [f"waiting  {question.question_id}  task {question.task_id}" for question in waiting]


def _clip(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 3].rstrip() + "..."


def controller_question(
    task_id: str,
    number: int,
    run_id: str,
    held: Sequence[Question],
    text: str,
    kind: QuestionKind,
    choices: tuple[str, ...],
    at: datetime,
    attempt_id: str | None = None,
) -> Question:
    """A question of the controller's about attempt `number`, after the ones the task has."""
    attempt = attempt_id or f"{task_id}-{number}"
    position = sum(
        question.attempt_id == attempt for question in held if question.task_id == task_id
    )
    return raised(
        AskedQuestion(kind=kind, text=_clip(text), choices=choices),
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
    text = f"Task {record.task_id} is blocked: {detail or 'no reason was recorded'}"
    return controller_question(
        record.task_id,
        record.attempts,
        record.run_id,
        held,
        text,
        QuestionKind.OTHER,
        (TRY_AGAIN, DROP),
        at,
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


def stuck_question(
    record: TaskRecord,
    earlier: AttemptRecord,
    latest: AttemptRecord,
    held: Sequence[Question],
    at: datetime,
) -> Question:
    """Attempt `latest` failed what `earlier` did, line for line: ask instead of trying again."""
    lines = [
        f"{entry.check_id}: {line}" for entry in feedback.failures(latest) for line in entry.lines
    ]
    shown = [f"- {line}" for line in lines[:LISTED_IDS]]
    if len(lines) > LISTED_IDS:
        shown.append(f"and {len(lines) - LISTED_IDS} more")
    parts = [
        f"Attempt {latest.number} of task {record.task_id} failed the same checks as attempt "
        f"{earlier.number}, with the same feedback. It is failing:",
        "\n".join(shown),
    ]
    reported = latest.result.uncertainties if latest.result else ()
    if reported:
        parts.append(
            "The worker reported these uncertainties:\n" + "\n".join(f"- {u}" for u in reported)
        )
    parts.append("Try again, or drop the task?")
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
    )


def dropped(question: Question) -> bool:
    """Whether the owner answered a question of the controller's by dropping the task."""
    return (
        question.asked_by is Asker.CONTROLLER
        and question.answer is not None
        and question.answer.strip().casefold() == DROP.casefold()
    )


def heal(records: Records, run: RunRecord, at: datetime) -> None:
    """Give a blocked task of a waiting run a question if it has none, so it can be answered."""
    asked = {question.task_id for question in records.questions(run.run_id)}
    found = [
        blocked_question(task, task.blocker, [], at)
        for task in records.tasks(run.run_id)
        if task.state is TaskState.BLOCKED and task.task_id not in asked
    ]
    if found:
        records.ask(found)

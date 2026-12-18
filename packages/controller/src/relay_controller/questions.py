"""The questions the controller writes itself, and whether a run with questions can be worked."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from relay_controller import feedback
from relay_domain.events import Actor, ActorKind
from relay_domain.options import lifted
from relay_domain.questions import (
    STOP,
    TRY_AGAIN,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    raised,
    with_stop,
    without_stop,
)
from relay_domain.results import ProposedDecision, ResultStatus, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_domain.workability import Workability as Workability
from relay_domain.workability import task_of
from relay_store.reading import resumable_tasks as resumable_tasks
from relay_store.reading import workability as workability
from relay_store.reading import workable as workable
from relay_store.records import Records

MIN_CHOICES = 2
FLAG_CHARS = 300
LISTED_IDS = 20
HELD_LINES = 10
HELD_CHARS = 1500
UNCERTAINTIES = 5
UNCERTAINTY_CHARS = 300
TEXT_LIMIT = 4000
DROPPED = "the owner dropped the task"
ESCALATED_REPEAT = "The dearer tier repeated the failure, so the check may be wrong."
STOPPED_CLOSER = Actor(kind=ActorKind.CONTROLLER, id="stop")
STOPPED_CLOSED = (
    "The controller closed this question because the owner stopped the task. "
    "The owner did not answer it."
)
STOP_NOTE = (
    f'Choose "{STOP}" exactly to fail the task; any other answer is passed to the next attempt.'
)

KEPT_NOTE = (
    f'Choose "{STOP}" exactly to fail the task; any other answer checks the same result again.'
)


def worth_asking(asked: AskedQuestion) -> bool:
    """Whether a question is a decision for the owner: not a stuck report, with alternatives.

    A worker's own copy of the reserved stop choice is not an alternative."""
    return asked.kind is not QuestionKind.STUCK and len(without_stop(asked.choices)) >= MIN_CHOICES


def _also_flags(asked: AskedQuestion, decisions: Sequence[ProposedDecision]) -> AskedQuestion:
    """The question with the decisions the worker flagged beside it added to its text."""
    tail = "\n\nThe worker also flags:\n" + "\n".join(
        f"- {_clip(item.summary, FLAG_CHARS)} ({_clip(item.rationale, FLAG_CHARS)})"
        for item in decisions
    )
    return asked.model_copy(update={"text": _clip(asked.text, TEXT_LIMIT - len(tail)) + tail})


def classified(result: TaskResult) -> TaskResult:
    """The result as it is stored.

    A question is kept only if it is worth asking, and a failed result keeps none. A result left
    with none does not ask: its decision flags move to `flagged`, and a blocked one becomes a
    failed one. The status the worker gave and the text of every question dropped are recorded.
    """
    found = tuple(lifted(asked) for asked in result.questions)
    kept = (
        () if result.status is ResultStatus.FAILED else tuple(a for a in found if worth_asking(a))
    )
    unsent = tuple(asked.text for asked in found if asked not in kept)
    if kept:
        if result.proposed_decisions:
            kept = (_also_flags(kept[0], result.proposed_decisions), *kept[1:])
        return result.model_copy(update={"questions": kept, "unsent": unsent})
    if not result.asks:
        return result
    status = ResultStatus.FAILED if result.status is ResultStatus.BLOCKED else result.status
    return result.model_copy(
        update={
            "status": status,
            "reported_status": result.status if status is not result.status else None,
            "questions": (),
            "proposed_decisions": (),
            "flagged": result.flagged + result.proposed_decisions,
            "unsent": unsent,
        }
    )


def gave_up(result: TaskResult) -> str:
    """The detail of an attempt whose worker could not do the task, with the questions it asked
    that were not put to the owner."""
    return "\n".join(
        [f"the worker gave up: {result.summary}"]
        + [f"A question it did not send to the owner: {text}" for text in result.unsent]
    )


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
    default_after: timedelta | None = None,
    default_choice: str | None = None,
) -> Question:
    """A question of the controller's about attempt `number`, after the ones the task has.

    `body` is cut to what the text limit leaves after `tail`, which is always kept whole: it
    holds what tells the owner how to answer. `default_choice` is taken `default_after` from
    `at` if the owner has not answered.
    """
    text = _clip(body, TEXT_LIMIT - len(tail) - 1) + "\n" + tail if tail else _clip(body)
    attempt = attempt_id or f"{task_id}-{number}"
    position = sum(
        question.attempt_id == attempt for question in held if question.task_id == task_id
    )
    return raised(
        AskedQuestion(kind=kind, text=text, choices=choices, default_choice=default_choice),
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt,
        number=number,
        position=position + 1,
        asked_by=Asker.CONTROLLER,
        at=at,
        default_after=default_after,
    )


def blocked_question(
    record: TaskRecord,
    detail: str,
    held: Sequence[Question],
    at: datetime,
    tail: str = STOP_NOTE,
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
        (TRY_AGAIN, STOP),
        at,
        tail=tail,
    )


def _raise(
    attempt: AttemptRecord,
    asked: AskedQuestion,
    position: int,
    by: Asker,
    at: datetime,
    default_after: timedelta | None = None,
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
        default_after=default_after,
    )


def owner_questions(
    attempt: AttemptRecord, at: datetime, default_after: timedelta | None = None
) -> list[Question]:
    """The questions an attempt that stopped for the owner leaves.

    The worker's own when it asked any, each taking the default the worker named after
    `default_after`; otherwise one for each decision it proposed that needs the owner, or one
    from its summary, none of which takes a default.
    """
    result = attempt.result
    assert result is not None
    if result.questions:
        return [
            _raise(attempt, asked, place, Asker.WORKER, at, default_after)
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


def _held_section(shown: Mapping[str, Sequence[str]]) -> str:
    """The held-out lines of each failing check, fenced so the next attempt never gets them."""
    blocks = []
    for check_id, lines in shown.items():
        kept = [feedback.clip(line, feedback.FEEDBACK_LINE_CHARS) for line in lines[:HELD_LINES]]
        if len(lines) > HELD_LINES:
            kept.append(f"and {len(lines) - HELD_LINES} more")
        blocks.append("\n".join([f"{check_id}:", *(f"- {line}" for line in kept)]))
    body = _clip("\n".join(blocks), HELD_CHARS)
    return "\n".join([feedback.HELD_OPEN, body, feedback.HELD_CLOSE])


def stuck_question(
    record: TaskRecord,
    earlier: AttemptRecord,
    latest: AttemptRecord,
    held: Sequence[Question],
    at: datetime,
    note: str = "",
    default_after: timedelta | None = None,
    held_output: Mapping[str, Sequence[str]] | None = None,
) -> Question:
    """Attempt `latest` failed what `earlier` did, line for line: ask instead of trying again.

    `held_output` holds, by held-out check, the failing test names or the lines of its output
    the feedback pattern matched. They are for the owner and are fenced out of what the next
    attempt is told.

    Trying again spends one attempt of the task's own ceiling, so it is the default, unless
    `note` says why the controller held back from retrying itself: then the owner decides."""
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
    ]
    if held_output:
        parts.append(_held_section(held_output))
    parts.append("Failing ids:\n" + "\n".join(_listed(lines, LISTED_IDS)))
    reported = [
        feedback.clip(item, UNCERTAINTY_CHARS)
        for item in (latest.result.uncertainties if latest.result else ())
    ]
    if reported:
        shown = "\n".join(_listed(reported, UNCERTAINTIES))
        parts.append("The worker reported these uncertainties:\n" + shown)
    if note:
        parts.append(note)
    return controller_question(
        record.task_id,
        latest.number,
        record.run_id,
        held,
        "\n".join(parts),
        QuestionKind.STUCK,
        (TRY_AGAIN, STOP),
        at,
        latest.attempt_id,
        tail=f"Try again, or stop the task?\n{STOP_NOTE}",
        default_after=None if note else default_after,
        default_choice=None if note else TRY_AGAIN,
    )


def ask(records: Records, found: Sequence[Question]) -> None:
    """Store questions for the owner, each with `STOP` as its last choice."""
    records.ask([q.model_copy(update={"choices": with_stop(q.choices)}) for q in found])


def heal(records: Records, run: RunRecord, at: datetime) -> None:
    """Give a blocked task of a waiting run a question if it has none, so it can be answered.

    A task whose question is stored but damaged is left alone; it is reported, not replaced."""
    asked = {question.task_id for question in records.questions(run.run_id)}
    asked |= {task_of(question_id) for question_id in records.damaged_questions(run.run_id)}
    found = [
        blocked_question(task, task.blocker, [], at)
        for task in records.tasks(run.run_id)
        if task.state is TaskState.BLOCKED and task.task_id not in asked
    ]
    if found:
        ask(records, found)

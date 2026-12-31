"""What the owner is to be told, found in the records the loop reads.

Every function takes ids, counts, states, and times, and returns the messages that are due.
None reads a question's text, a blocker, a publish problem, or an exception: those fields are
not parameters. `publish_late` looks at the start of a problem only to see that it is one of the
sentences of `relay_domain.publishing`; none of it reaches a message.
Each compares one time with the cutover and says nothing about what happened before it. A
message whose id is not letters, digits, and hyphens is left out and counted in `Found.skipped`,
and the others are still returned.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

from relay_controller.enduring import backoff, notice_due
from relay_controller.messages import (
    Ident,
    Kind,
    Message,
    compose,
    damaged_key,
    defaulted_key,
    disk_key,
    late_key,
    month_key,
    parked_key,
    publish_key,
    publishing_key,
    question_key,
    run_key,
    step_key,
    task_key,
)
from relay_domain.events import ActorKind
from relay_domain.publishing import PublishRequest, opened_late
from relay_domain.questions import Question, defaulting, link_answerable
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal
from relay_domain.tasks import TaskRecord


class Found(list[Message]):
    """The messages due, and how many more were left out for an id that does not fit."""

    skipped = 0


def _found(builds: Iterable[Callable[[], Message]]) -> Found:
    found = Found()
    for build in builds:
        try:
            found.append(build())
        except ValueError:
            found.skipped += 1
    return found


def highest_threshold(count: int, limit: int) -> int | None:
    """The largest count at or below `count` that `notice_due` tells of, or None."""
    first = limit + 1
    if count < first:
        return None
    return first << ((count // first).bit_length() - 1)


FINISHED = (RunState.COMPLETED_WITH_PR, RunState.MERGED)
FAILED = (RunState.FAILED, RunState.INCOMPLETE)


def questions(
    run: RunRecord, project: str, pending: Sequence[Question], cutover: datetime
) -> Found:
    """One message per attempt that has pending questions, at the time its first was asked.

    The link opens the first of them. The message says which choice is taken, and when, only
    for an attempt with one pending question; with several it would not say which one. Silent unless the run is waiting for input.
    """
    if run.state is not RunState.NEEDS_INPUT:
        return Found()
    by_attempt: dict[str, list[Question]] = {}
    for question in pending:
        by_attempt.setdefault(question.attempt_id, []).append(question)
    firsts = [
        (attempt, min(asked, key=lambda q: (q.asked_at, q.question_id)), len(asked))
        for attempt, asked in sorted(by_attempt.items())
    ]
    return _found(
        partial(_question, run, project, attempt, first, count)
        for attempt, first, count in firsts
        if first.asked_at >= cutover
    )


def _default_number(question: Question) -> int | None:
    """Which of the choices, counted from 1, the question takes if unanswered, when one is."""
    if not defaulting(question) or question.default_choice is None:
        return None
    return question.choices.index(question.default_choice) + 1


def _question(run: RunRecord, project: str, attempt: str, first: Question, count: int) -> Message:
    number = _default_number(first) if count == 1 else None
    message = compose(
        Kind.QUESTION,
        question_key(Ident(run.run_id), Ident(attempt)),
        project=Ident(project),
        run_id=Ident(run.run_id),
        question_id=Ident(first.question_id),
        count=count,
        at=first.asked_at,
        answer_version=first.version if link_answerable(first) else None,
        choice=number,
        default_at=None if number is None else first.default_at,
    )
    if message.answerable is None or count != 1:
        return message
    return replace(message, answerable=replace(message.answerable, choices=first.choices))


def defaulted(
    run: RunRecord, project: str, answered: Sequence[Question], cutover: datetime
) -> Found:
    """One message for each question the controller answered with its default since the cutover."""
    builds = []
    for question in answered:
        at, choice = question.answered_at, question.default_choice
        by = question.answered_by
        if by is None or by.kind is not ActorKind.DEFAULT or at is None or at < cutover:
            continue
        if choice is not None and choice in question.choices:
            builds.append(
                partial(_defaulted, run, project, question, question.choices.index(choice) + 1, at)
            )
    return _found(builds)


def _defaulted(
    run: RunRecord, project: str, question: Question, number: int, at: datetime
) -> Message:
    return compose(
        Kind.QUESTION_DEFAULTED,
        defaulted_key(Ident(run.run_id), Ident(question.question_id)),
        project=Ident(project),
        run_id=Ident(run.run_id),
        question_id=Ident(question.question_id),
        choice=number,
        at=at,
    )


def ready_to_publish(
    run: RunRecord,
    project: str,
    request: PublishRequest | None,
    loop_files: bool,
    reached: datetime | None,
    cutover: datetime,
) -> Found:
    """The run is in publishing, nobody has asked to publish it, and the loop will not.

    `loop_files` is whether the loop's own choice for the run is to make the request; then
    this is silent. The time compared is when the run reached publishing.
    """
    if run.state is not RunState.PUBLISHING or request is not None or reached is None:
        return Found()
    if reached < cutover or loop_files:
        return Found()
    return _found(
        [
            lambda: compose(
                Kind.READY_TO_PUBLISH,
                publishing_key(Ident(run.run_id), run.version),
                project=Ident(project),
                run_id=Ident(run.run_id),
                at=reached,
            )
        ]
    )


def ended(
    run: RunRecord, project: str, cutover: datetime, stopped: Callable[[], bool] = lambda: False
) -> Found:
    """A run that finished or failed, at the time of its last move. A cancelled run is silent.

    A failed run is not urgent when `stopped` says the owner stopped every task that failed.
    """
    if run.state in FINISHED:
        kind = Kind.RUN_FINISHED
    elif run.state in FAILED:
        kind = Kind.RUN_FAILED
    else:
        return Found()
    if run.updated_at < cutover:
        return Found()
    return _found(
        [
            lambda: compose(
                kind,
                run_key(Ident(run.run_id), run.state),
                project=Ident(project),
                run_id=Ident(run.run_id),
                state=run.state,
                at=run.updated_at,
                urgent=False if kind is Kind.RUN_FAILED and stopped() else None,
            )
        ]
    )


def publish_stuck(
    run: RunRecord,
    project: str,
    request: PublishRequest | None,
    stuck_request: datetime | None,
    cutover: datetime,
) -> Found:
    """The loop marked this run's current request stuck; the time compared is when it was made."""
    if (
        run.state is not RunState.PUBLISHING
        or request is None
        or stuck_request != request.requested_at
        or request.requested_at < cutover
    ):
        return Found()
    return _found(
        [
            lambda: compose(
                Kind.PUBLISH_STUCK,
                publish_key(Ident(run.run_id), request.requested_at),
                project=Ident(project),
                run_id=Ident(run.run_id),
                at=request.requested_at,
            )
        ]
    )


def publish_late(
    run: RunRecord, project: str, request: PublishRequest | None, cutover: datetime
) -> Found:
    """The run ended without its pull request, and the request says one may exist: open, merged,
    or not checked for.

    The time compared is when that was recorded.
    """
    if (
        not is_terminal(run.state)
        or run.state in FINISHED
        or request is None
        or not opened_late(request)
        or request.attempted_at is None
        or request.attempted_at < cutover
    ):
        return Found()
    at = request.attempted_at
    return _found(
        [
            lambda: compose(
                Kind.PUBLISH_LATE,
                late_key(Ident(run.run_id), at),
                project=Ident(project),
                run_id=Ident(run.run_id),
                at=at,
            )
        ]
    )


def task_infrastructure(
    run: RunRecord,
    project: str,
    tasks: Sequence[TaskRecord],
    limit: int,
    cutover: datetime,
) -> Found:
    """For each task that has not ended, the highest notice threshold its failures have reached.

    The time compared is the task's last move.
    """
    return _found(
        partial(_task, run, project, task, threshold)
        for task in tasks
        if not is_terminal(task.state)
        and (threshold := highest_threshold(task.infrastructure_retries, limit)) is not None
        and task.updated_at >= cutover
    )


def _task(run: RunRecord, project: str, task: TaskRecord, threshold: int) -> Message:
    return compose(
        Kind.TASK_INFRASTRUCTURE,
        task_key(Ident(run.run_id), Ident(task.task_id), threshold),
        project=Ident(project),
        run_id=Ident(run.run_id),
        task_id=Ident(task.task_id),
        count=threshold,
        at=task.updated_at,
    )


def steps_failing(
    run: RunRecord, project: str, count: int | None, not_before: datetime, cutover: datetime
) -> Found:
    """The run's steps failed `count` times in a row, at a threshold the loop tells of.

    The time compared is the latest failure, `not_before` less its backoff.
    """
    if count is None or not notice_due(count, 0):
        return Found()
    failed_at = not_before - backoff(count)
    if failed_at < cutover:
        return Found()
    return _found(
        [
            lambda: compose(
                Kind.LOOP_TROUBLE,
                step_key(Ident(run.run_id), count),
                project=Ident(project),
                run_id=Ident(run.run_id),
                count=count,
                at=failed_at,
            )
        ]
    )


def damaged(run_id: str, project: str, last_move: datetime, cutover: datetime) -> Found:
    """A run whose record cannot be read, at the time of its last audit event."""
    if last_move < cutover:
        return Found()
    return _found(
        [
            lambda: compose(
                Kind.LOOP_TROUBLE,
                damaged_key(Ident(run_id)),
                project=Ident(project),
                run_id=Ident(run_id),
                at=last_move,
            )
        ]
    )


def parked(
    run_id: str,
    kind: str,
    version: int | None,
    parked_at: datetime,
    cancel: bool = True,
    project: str | None = None,
) -> Found:
    """A run the loop stopped retrying because its stored record or manifest stays damaged."""
    if version is None:
        prefix = "unread"
    elif kind == "control":
        prefix = "control"
    else:
        prefix = (
            ("newer" if kind == "newer" else "parked")
            if cancel
            else ("newerkept" if kind == "newer" else "kept")
        )
    return _found(
        [
            lambda: compose(
                Kind.LOOP_TROUBLE,
                parked_key(prefix, Ident(run_id), version),
                project=None if project is None else Ident(project),
                run_id=Ident(run_id),
                at=parked_at,
            )
        ]
    )


def disk_short(began: datetime | None, cutover: datetime) -> Found:
    """Work stopped for a short disk, in the episode that began at `began`.

    Silent when no episode is in force.
    """
    if began is None or began < cutover:
        return Found()
    return _found([lambda: compose(Kind.DISK_SHORT, disk_key(began), at=began)])


def month_limit(began: datetime | None, cutover: datetime) -> Found:
    """The store is held for the month's limit, from `began`, the time the hold was set.

    The month is the UTC month of `began`. Silent when nothing holds the store for the month.
    """
    if began is None or began < cutover:
        return Found()
    month = began.astimezone(UTC).date().replace(day=1)
    return _found([lambda: compose(Kind.MONTH_LIMIT, month_key(month), month=month, at=began)])

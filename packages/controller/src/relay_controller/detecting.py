"""What the owner is to be told, found in the records the loop reads.

Every function takes ids, counts, states, and times, and returns the messages that are due.
None reads a question's text, a blocker, a publish problem, or an exception: those fields are
not parameters. Each compares one time with the cutover and says nothing about what happened
before it. An id that is not letters, digits, and hyphens raises `ValueError`.
"""

from collections.abc import Sequence
from datetime import datetime

from relay_controller.enduring import backoff, notice_due
from relay_controller.messages import (
    Ident,
    Kind,
    Message,
    compose,
    damaged_key,
    publish_key,
    publishing_key,
    question_key,
    run_key,
    step_key,
    task_key,
)
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord

FINISHED = (RunState.COMPLETED_WITH_PR, RunState.MERGED)
FAILED = (RunState.FAILED, RunState.INCOMPLETE)


def questions(
    run: RunRecord, project: str, pending: Sequence[Question], cutover: datetime
) -> list[Message]:
    """One message per attempt that has pending questions, at the time its first was asked.

    The link opens the first of them. Silent unless the run is waiting for input.
    """
    if run.state is not RunState.NEEDS_INPUT:
        return []
    by_attempt: dict[str, list[Question]] = {}
    for question in pending:
        by_attempt.setdefault(question.attempt_id, []).append(question)
    found = []
    for attempt, asked in sorted(by_attempt.items()):
        first = min(asked, key=lambda question: (question.asked_at, question.question_id))
        if first.asked_at >= cutover:
            found.append(
                compose(
                    Kind.QUESTION,
                    question_key(Ident(run.run_id), Ident(attempt)),
                    project=Ident(project),
                    run_id=Ident(run.run_id),
                    question_id=Ident(first.question_id),
                    count=len(asked),
                    at=first.asked_at,
                )
            )
    return found


def ready_to_publish(
    run: RunRecord,
    project: str,
    request: PublishRequest | None,
    automatic: bool,
    reached: datetime | None,
    loop_cutover: datetime,
    cutover: datetime,
) -> list[Message]:
    """The run is in publishing, nobody has asked to publish it, and the loop will not.

    The loop asks itself when the policy publishes automatically and the run reached publishing
    at or after `loop_cutover`; then this is silent. The time compared is when the run reached
    publishing.
    """
    if run.state is not RunState.PUBLISHING or request is not None or reached is None:
        return []
    if reached < cutover or (automatic and reached >= loop_cutover):
        return []
    return [
        compose(
            Kind.READY_TO_PUBLISH,
            publishing_key(Ident(run.run_id), run.version),
            project=Ident(project),
            run_id=Ident(run.run_id),
            at=reached,
        )
    ]


def ended(run: RunRecord, project: str, cutover: datetime) -> list[Message]:
    """A run that finished or failed, at the time of its last move. A cancelled run is silent."""
    if run.state in FINISHED:
        kind = Kind.RUN_FINISHED
    elif run.state in FAILED:
        kind = Kind.RUN_FAILED
    else:
        return []
    if run.updated_at < cutover:
        return []
    return [
        compose(
            kind,
            run_key(Ident(run.run_id), run.state),
            project=Ident(project),
            run_id=Ident(run.run_id),
            state=run.state,
            at=run.updated_at,
        )
    ]


def publish_stuck(
    run: RunRecord,
    project: str,
    request: PublishRequest | None,
    stuck_request: datetime | None,
    cutover: datetime,
) -> list[Message]:
    """The loop marked this run's current request stuck; the time compared is when it was made."""
    if (
        run.state is not RunState.PUBLISHING
        or request is None
        or stuck_request != request.requested_at
        or request.requested_at < cutover
    ):
        return []
    return [
        compose(
            Kind.PUBLISH_STUCK,
            publish_key(Ident(run.run_id), request.requested_at),
            project=Ident(project),
            run_id=Ident(run.run_id),
            at=request.requested_at,
        )
    ]


def task_infrastructure(
    run: RunRecord,
    project: str,
    tasks: Sequence[TaskRecord],
    limit: int,
    cutover: datetime,
) -> list[Message]:
    """A task waiting to retry whose infrastructure failures are at a notice threshold.

    The time compared is the task's last move, which is the retry that reached the count.
    """
    return [
        compose(
            Kind.TASK_INFRASTRUCTURE,
            task_key(Ident(run.run_id), Ident(task.task_id), task.infrastructure_retries),
            project=Ident(project),
            run_id=Ident(run.run_id),
            task_id=Ident(task.task_id),
            count=task.infrastructure_retries,
            at=task.updated_at,
        )
        for task in tasks
        if task.state is TaskState.READY
        and task.infrastructure_retries >= 1
        and notice_due(task.infrastructure_retries, limit)
        and task.updated_at >= cutover
    ]


def steps_failing(
    run: RunRecord, project: str, count: int | None, not_before: datetime, cutover: datetime
) -> list[Message]:
    """The run's steps failed `count` times in a row, at a threshold the loop tells of.

    The time compared is the latest failure, `not_before` less its backoff.
    """
    if count is None or not notice_due(count, 0):
        return []
    failed_at = not_before - backoff(count)
    if failed_at < cutover:
        return []
    return [
        compose(
            Kind.LOOP_TROUBLE,
            step_key(Ident(run.run_id), count),
            project=Ident(project),
            run_id=Ident(run.run_id),
            count=count,
            at=failed_at,
        )
    ]


def damaged(run_id: str, project: str, last_move: datetime, cutover: datetime) -> list[Message]:
    """A run whose record cannot be read, at the time of its last audit event."""
    if last_move < cutover:
        return []
    return [
        compose(
            Kind.LOOP_TROUBLE,
            damaged_key(Ident(run_id)),
            project=Ident(project),
            run_id=Ident(run_id),
            at=last_move,
        )
    ]

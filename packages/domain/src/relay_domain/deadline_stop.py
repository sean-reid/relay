"""Whether a carry of a run would stop it for its deadline."""

from collections.abc import Iterable
from datetime import datetime

from relay_domain.held import Held, passed
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord

DEADLINE = "the run passed its deadline"
EXPIRING = (RunState.QUEUED, RunState.RUNNING)


def stop_begun(tasks: Iterable[TaskRecord]) -> bool:
    """Whether a stop for the deadline has begun: a task cancelled with the deadline as blocker."""
    return any(task.state is TaskState.CANCELLED and task.blocker == DEADLINE for task in tasks)


def past_deadline(
    run: RunRecord, hours: int, questions: Iterable[Question], now: datetime, held: Held
) -> bool:
    """Whether a queued or running run is past its deadline, counted from the questions it
    holds and the time it was held."""
    return run.state in EXPIRING and passed(run.submitted_at, hours, questions, now, held)


def stop_due(
    run: RunRecord,
    hours: int,
    tasks: Iterable[TaskRecord],
    questions: Iterable[Question],
    now: datetime,
    held: Held,
) -> bool:
    """Whether a carry of the run would stop it for its deadline."""
    return stop_begun(tasks) or past_deadline(run, hours, questions, now, held)

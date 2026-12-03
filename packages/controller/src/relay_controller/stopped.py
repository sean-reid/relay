"""Whether a run ended only because the owner stopped its tasks."""

from collections.abc import Sequence

from relay_controller.questions import DROPPED
from relay_domain.events import EntityKind, Event
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_store.records import Records

DEPENDANT_CANCELLED = "a task it depends on failed"
ENDED_PREFIX = "failed tasks: "


def owner_stopped(records: Records, run: RunRecord) -> bool:
    """True only when the run ended through the normal conclusion and nothing but the owner's
    stops failed it.

    The run's last move must be to its present state with the reason the conclusion writes,
    `failed tasks: ` and exactly the failed tasks, and every task must be accepted, failed with
    the owner's stop as its blocker, or cancelled as a dependant. A run that failed another way
    has another reason, and a deadline stop prefixes its own. Any error reading the records
    answers False.
    """
    try:
        return _stopped(records, run)
    except Exception:
        return False


def _stopped(records: Records, run: RunRecord) -> bool:
    if run.state not in (RunState.INCOMPLETE, RunState.FAILED):
        return False
    tasks = records.tasks(run.run_id)
    failed = {task.task_id for task in tasks if task.state is TaskState.FAILED}
    if not failed or any(
        task.blocker != DROPPED for task in tasks if task.state is TaskState.FAILED
    ):
        return False
    events = records.events(run.run_id)
    moves = [event for event in events if event.entity is EntityKind.RUN]
    last = max(moves, key=lambda event: event.new_version, default=None)
    if last is None or last.new_state != run.state.value:
        return False
    if not last.rationale.startswith(ENDED_PREFIX):
        return False
    if set(last.rationale.removeprefix(ENDED_PREFIX).split(", ")) != failed:
        return False
    for task in tasks:
        if task.state is TaskState.ACCEPTED or task.state is TaskState.FAILED:
            continue
        if task.state is not TaskState.CANCELLED or not _dependant(events, task.task_id):
            return False
    return True


def _dependant(events: Sequence[Event], task_id: str) -> bool:
    moves = [
        event
        for event in events
        if event.entity is EntityKind.TASK
        and event.task_id == task_id
        and event.new_state == TaskState.CANCELLED.value
    ]
    last = max(moves, key=lambda event: event.new_version, default=None)
    return last is not None and last.rationale == DEPENDANT_CANCELLED

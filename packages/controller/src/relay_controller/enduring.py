"""The mode in which infrastructure failures retry with backoff and never end a task."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from relay_controller.notices import Notice
from relay_controller.session import Session
from relay_domain.states import FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.records import Records

FIRST_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)
NOTICE_REASON = "attempts keep failing for infrastructure reasons"
INFRASTRUCTURE = (FailureCategory.INFRASTRUCTURE, FailureCategory.TIMEOUT)


def backoff(retries: int) -> timedelta:
    """The wait after the `retries`th infrastructure failure: 30 seconds, doubling, one hour at most."""
    if retries < 1:
        return timedelta(0)
    return min(FIRST_BACKOFF * (1 << min(retries - 1, 16)), MAX_BACKOFF)


def failed_for_infrastructure(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> bool:
    """Whether the task's latest attempt ended for an infrastructure reason.

    An attempt number with no record is one the controller stopped inside, which counts. A
    task blocked by a dependency conflict right after such a failure still backs off once when
    resumed.
    """
    if record.attempts < 1:
        return False
    latest = next((a for a in attempts if a.number == record.attempts), None)
    return latest is None or latest.failure_category in INFRASTRUCTURE


def not_before(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> datetime | None:
    """When a ready task whose latest attempt failed for infrastructure reasons may start again."""
    if record.state is not TaskState.READY or record.infrastructure_retries < 1:
        return None
    if not failed_for_infrastructure(record, attempts):
        return None
    return record.updated_at + backoff(record.infrastructure_retries)


def wake(records: Records, run_id: str, now: datetime) -> datetime | None:
    """The earliest time a ready task of the run stops backing off, or None when none is.

    It does not consider the run's deadline, so a caller that waits only until then may find
    the run past its deadline late.
    """
    due = [
        when
        for task in records.tasks(run_id)
        if task.state is TaskState.READY
        and task.infrastructure_retries >= 1
        and (when := not_before(task, records.attempts(run_id, task.task_id))) is not None
        and when > now
    ]
    return min(due, default=None)


def notice_due(count: int, limit: int) -> bool:
    """Whether the count is the first past `limit`, or a doubling of it."""
    first = limit + 1
    if count < first or count % first:
        return False
    steps = count // first
    return steps & (steps - 1) == 0


class Enduring(Session):
    def _retry_infrastructure(self, record: TaskRecord, detail: str) -> None:
        if not self.enduring:
            super()._retry_infrastructure(record, detail)
            return
        used = record.infrastructure_retries + 1
        self._move(record, TaskState.READY, f"retrying: {detail}", infrastructure_retries=used)
        if notice_due(used, self.manifest.execution.max_infrastructure_retries):
            self._tell(record.task_id, used)

    def _tell(self, task_id: str, count: int) -> None:
        notice = Notice(self.run_id, task_id, NOTICE_REASON, count, self.clock())
        try:
            self.notifier.notify(notice)
        except Exception as error:
            self._say(f"the notice for {task_id} was not delivered ({type(error).__name__})")

    def _unfit(self, record: TaskRecord, detail: str) -> None:
        """Block the task for the owner, or in enduring mode retry it: an answer cannot fix this."""
        if self.enduring:
            self._retry_infrastructure(record, detail)
        else:
            self._block(record, detail)

    def _startable(self, record: TaskRecord, now: datetime) -> bool:
        if record.state is not TaskState.READY:
            return False
        if not self.enduring or record.infrastructure_retries < 1:
            return True
        attempts = self.records.attempts(self.run_id, record.task_id)
        due = not_before(record, attempts)
        return due is None or due <= now

    def _backing_off(self) -> bool:
        if not self.enduring:
            return False
        now = self.clock()
        return any(
            record.state is TaskState.READY and not self._startable(record, now)
            for record in self._tasks().values()
        )

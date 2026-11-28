"""The mode in which infrastructure failures retry with backoff and never end a task."""

from collections.abc import Iterable
from datetime import datetime, timedelta

from relay_controller.notices import Notice
from relay_controller.session import Session
from relay_domain.states import TaskState
from relay_domain.tasks import TaskRecord

FIRST_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)
NOTICE_REASON = "attempts keep failing for infrastructure reasons"


def backoff(retries: int) -> timedelta:
    """The wait after the `retries`th infrastructure failure: 30 seconds, doubling, one hour at most."""
    if retries < 1:
        return timedelta(0)
    return min(FIRST_BACKOFF * (1 << min(retries - 1, 16)), MAX_BACKOFF)


def not_before(record: TaskRecord) -> datetime | None:
    """When a ready task that has failed for infrastructure reasons may start again."""
    if record.state is not TaskState.READY or record.infrastructure_retries < 1:
        return None
    return record.updated_at + backoff(record.infrastructure_retries)


def wake(tasks: Iterable[TaskRecord], now: datetime) -> datetime | None:
    """The earliest time a task of the run stops backing off, or None when none is."""
    waiting = [due for task in tasks if (due := not_before(task)) is not None and due > now]
    return min(waiting, default=None)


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
            self.notifier.notify(
                Notice(self.run_id, record.task_id, NOTICE_REASON, used, self.clock())
            )

    def _startable(self, record: TaskRecord, now: datetime) -> bool:
        if record.state is not TaskState.READY:
            return False
        due = not_before(record) if self.enduring else None
        return due is None or due <= now

    def _backing_off(self) -> bool:
        if not self.enduring:
            return False
        now = self.clock()
        return any(
            record.state is TaskState.READY and not self._startable(record, now)
            for record in self._tasks().values()
        )

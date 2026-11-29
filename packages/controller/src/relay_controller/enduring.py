"""The mode in which infrastructure failures retry with backoff and never end a task."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from relay_controller.check_result import SANDBOX_FAILED
from relay_controller.notices import Notice
from relay_controller.session import Session
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import Question
from relay_domain.states import FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.records import Records

FIRST_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)
ENVIRONMENT_ERROR_LIMIT = 5
NOTICE_REASON = "attempts keep failing for infrastructure reasons"
INFRASTRUCTURE = (FailureCategory.INFRASTRUCTURE, FailureCategory.TIMEOUT)


def backoff(retries: int) -> timedelta:
    """The wait after the `retries`th infrastructure failure: 30 seconds, doubling, one hour at most."""
    if retries < 1:
        return timedelta(0)
    return min(FIRST_BACKOFF * (1 << min(retries - 1, 16)), MAX_BACKOFF)


def failed_for_infrastructure(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> bool:
    """Whether the task's latest attempt ended for an infrastructure reason.

    An attempt number with no record is one the controller stopped inside, which counts.
    """
    if record.attempts < 1:
        return False
    latest = next((a for a in attempts if a.number == record.attempts), None)
    return latest is None or latest.failure_category in INFRASTRUCTURE


def environment_error(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended because a check could not run in its environment: an image or
    driver fault, or a program the candidate does not own that is missing.

    A check that the sandbox itself failed to run is the infrastructure's, so it does not count.
    """
    return attempt.failure_category is FailureCategory.INFRASTRUCTURE and any(
        check.outcome is CheckOutcome.ENVIRONMENT_ERROR
        and not check.detail.startswith(SANDBOX_FAILED)
        for check in attempt.checks
    )


def environment_errors_in_a_row(
    record: TaskRecord, attempts: Sequence[AttemptRecord], questions: Sequence[Question]
) -> int:
    """How many of the task's latest attempts, counting back from the last, ended in an
    environment error. An attempt of any other kind, or one the owner has answered a question
    about, ends the count."""
    answered = {question.attempt_id for question in questions if not question.pending}
    by_number = {attempt.number: attempt for attempt in attempts}
    count = 0
    for number in range(record.attempts, 0, -1):
        attempt = by_number.get(number)
        if attempt is None or attempt.attempt_id in answered or not environment_error(attempt):
            break
        count += 1
    return count


def not_before(
    record: TaskRecord, attempts: Sequence[AttemptRecord], questions: Sequence[Question] = ()
) -> datetime | None:
    """When a ready task whose latest attempt failed for infrastructure reasons may start again.

    A task whose latest attempt has an answered question starts at once: the owner has said to
    try again.
    """
    if record.state is not TaskState.READY or record.infrastructure_retries < 1:
        return None
    if not failed_for_infrastructure(record, attempts):
        return None
    latest = f"{record.task_id}-{record.attempts}"
    if any(q.attempt_id == latest and not q.pending for q in questions):
        return None
    return record.updated_at + backoff(record.infrastructure_retries)


def wake(records: Records, run_id: str, now: datetime) -> datetime | None:
    """The earliest time a ready task of the run stops backing off, or None when none is.

    It does not consider the run's deadline, so a caller that waits only until then may find
    the run past its deadline late.
    """
    asked = records.questions(run_id)
    due = [
        when
        for task in records.tasks(run_id)
        if task.state is TaskState.READY
        and task.infrastructure_retries >= 1
        and (when := not_before(task, records.attempts(run_id, task.task_id), asked)) is not None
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
        """Block the task for the owner. In enduring mode retry it instead, until its attempts
        have ended in an environment error `ENVIRONMENT_ERROR_LIMIT` times in a row."""
        if self.enduring and not self._unfixable(record):
            self._retry_infrastructure(record, detail)
        else:
            self._block(record, detail)

    def _unfixable(self, record: TaskRecord) -> bool:
        attempts = self.records.attempts(self.run_id, record.task_id)
        found = environment_errors_in_a_row(record, attempts, self._asked(record))
        return found >= ENVIRONMENT_ERROR_LIMIT

    def _asked(self, record: TaskRecord) -> list[Question]:
        return [q for q in self.records.questions(self.run_id) if q.task_id == record.task_id]

    def _startable(self, record: TaskRecord, now: datetime) -> bool:
        if record.state is not TaskState.READY:
            return False
        if not self.enduring or record.infrastructure_retries < 1:
            return True
        attempts = self.records.attempts(self.run_id, record.task_id)
        due = not_before(record, attempts, self._asked(record))
        return due is None or due <= now

    def _backing_off(self) -> bool:
        if not self.enduring:
            return False
        now = self.clock()
        return any(
            record.state is TaskState.READY and not self._startable(record, now)
            for record in self._tasks().values()
        )

"""The mode in which infrastructure failures retry with backoff and never end a task."""

from collections.abc import Callable, Hashable, Sequence
from datetime import datetime

from relay_controller.check_result import is_sandbox_failure
from relay_controller.crashes import (
    LIMITED,
    crash_key,
    crash_rung,
    passed_over,
    quoted,
)
from relay_controller.kept import unchecked
from relay_controller.notices import Notice
from relay_controller.session import Session
from relay_controller.snapshot_checks import is_base_cut_short
from relay_controller.worker import HOST_STOPPED
from relay_domain.acceptance import CheckOutcome
from relay_domain.backoff import FIRST_BACKOFF as FIRST_BACKOFF
from relay_domain.backoff import MAX_BACKOFF as MAX_BACKOFF
from relay_domain.backoff import backoff as backoff
from relay_domain.questions import Question
from relay_domain.quoted import QUOTE_INTRO
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.records import Records

ENVIRONMENT_ERROR_LIMIT = 5
NOTICE_REASON = "attempts keep failing for infrastructure reasons"
REPEATED_REASON = "attempts keep ending in the same failure, so the task failed"
CRASHING_REASON = "attempts keep crashing, so the task failed"
INFRASTRUCTURE = (FailureCategory.INFRASTRUCTURE, FailureCategory.TIMEOUT)


def failed_for_infrastructure(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> bool:
    """Whether the task's latest attempt ended for an infrastructure reason.

    An attempt number with no record is one the controller stopped inside, which counts.
    """
    if record.attempts < 1:
        return False
    latest = next((a for a in attempts if a.number == record.attempts), None)
    return latest is None or latest.failure_category in INFRASTRUCTURE or unchecked(latest)


def environment_error(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended because a check could not run in its environment: an image or
    driver fault, or a program the candidate does not own that is missing, or the attempt's own
    container was killed by a memory limit this machine had lowered.

    A check that the sandbox itself failed to run is the infrastructure's, so it does not count.
    """
    if attempt.state is AttemptState.CRASHED and attempt.detail.startswith(LIMITED):
        return True
    return attempt.failure_category is FailureCategory.INFRASTRUCTURE and any(
        check.outcome is CheckOutcome.ENVIRONMENT_ERROR and not is_sandbox_failure(check.detail)
        for check in attempt.checks
    )


def base_cut_short(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended because a snapshot check's run on the base tree timed out or was
    killed."""
    return attempt.failure_category is FailureCategory.INFRASTRUCTURE and any(
        check.outcome is CheckOutcome.INCONCLUSIVE and is_base_cut_short(check.detail)
        for check in attempt.checks
    )


def in_a_row(
    record: TaskRecord,
    attempts: Sequence[AttemptRecord],
    questions: Sequence[Question],
    key: Callable[[AttemptRecord], Hashable | None],
    passing_over: Callable[[AttemptRecord], bool] = lambda attempt: False,
) -> int:
    """How many of the task's latest attempts, counting back from the last, ended with the same
    `key`. An attempt whose key is None or differs, or one the owner has answered a question
    about, ends the count; one `passing_over` holds is neither counted nor ends it.

    Both bounds on a task that fails the same way again and again, the environment error limit
    and the repeated crash limit, count this way.
    """
    answered = {question.attempt_id for question in questions if not question.pending}
    by_number = {attempt.number: attempt for attempt in attempts}
    count = 0
    first: Hashable | None = None
    for number in range(record.attempts, 0, -1):
        attempt = by_number.get(number)
        if attempt is None:
            break
        if passing_over(attempt):
            continue
        found = key(attempt)
        if attempt.attempt_id in answered or found is None or (count and found != first):
            break
        first = found
        count += 1
    return count


def environment_errors_in_a_row(
    record: TaskRecord, attempts: Sequence[AttemptRecord], questions: Sequence[Question]
) -> int:
    """How many of the task's latest attempts ended in an environment error."""
    return in_a_row(record, attempts, questions, lambda a: True if environment_error(a) else None)


def base_cuts_in_a_row(
    record: TaskRecord, attempts: Sequence[AttemptRecord], questions: Sequence[Question]
) -> int:
    """How many of the task's latest attempts ended with a base-tree run cut short."""
    return in_a_row(record, attempts, questions, lambda a: True if base_cut_short(a) else None)


def crashes_in_a_row(
    record: TaskRecord,
    attempts: Sequence[AttemptRecord],
    questions: Sequence[Question],
    same_failure: bool = True,
) -> int:
    """How many of the task's latest attempts, on the rung of the last, ended in a worker crash
    no outage explains, and with `same_failure` in the same one. An attempt a hold or the owner
    cancelled, and one an outage ended, say nothing about the request and are passed over."""
    key = crash_key if same_failure else crash_rung
    return in_a_row(record, attempts, questions, key, passed_over)


def not_before(
    record: TaskRecord, attempts: Sequence[AttemptRecord], questions: Sequence[Question] = ()
) -> datetime | None:
    """When a ready task whose latest attempt failed for infrastructure reasons may start again.

    A task whose latest attempt has an answered question starts at once: the owner has said to
    try again. A kept candidate's attempt stays open after the answer, so it is not exempt; the
    answer resets the task's retries instead.
    """
    if record.state is not TaskState.READY or record.infrastructure_retries < 1:
        return None
    if record.blocker == HOST_STOPPED or not failed_for_infrastructure(record, attempts):
        return None
    latest = f"{record.task_id}-{record.attempts}"
    held = any(a.number == record.attempts and unchecked(a) for a in attempts)
    if not held and any(q.attempt_id == latest and not q.pending for q in questions):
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
        attempts = self.records.attempts(self.run_id, record.task_id)
        cuts = base_cuts_in_a_row(record, attempts, self._asked(record))
        if cuts > self.manifest.execution.max_infrastructure_retries:
            self._block(
                record, f"the base tree run was cut short in the last {cuts} attempts: {detail}"
            )
            return
        used = record.infrastructure_retries + 1
        self._move(record, TaskState.READY, f"retrying: {detail}", infrastructure_retries=used)
        if notice_due(used, self.manifest.execution.max_infrastructure_retries):
            self._tell(record.task_id, used)

    def _after_crash(self, record: TaskRecord, rationale: str) -> None:
        """Retry the task after its worker crashed, or fail it when its latest attempts, as many
        as `max_infrastructure_retries` plus one, all ended in the same crash that no outage
        explains, or twice as many ended in any such crash."""
        if rationale.startswith(LIMITED):
            self._unfit(record, rationale)
            return
        if self.enduring:
            attempts = self.records.attempts(self.run_id, record.task_id)
            if attempts and not passed_over(attempts[-1]) and self._bound_crashes(record, attempts):
                return
        self._retry_infrastructure(record, rationale)

    def _bound_crashes(self, record: TaskRecord, attempts: Sequence[AttemptRecord]) -> bool:
        """Fail the task when a bound is reached, and say whether it did."""
        limit = self.manifest.execution.max_infrastructure_retries + 1
        asked = self._asked(record)
        last = next((a for a in reversed(attempts) if crash_key(a) is not None), None)
        if last is None:
            return False
        same = crashes_in_a_row(record, attempts, asked)
        if same >= limit:
            said = f"the same failure ended the last {same} attempts"
            self._fail_crashed(record, said, same, last, REPEATED_REASON)
            return True
        any_text = crashes_in_a_row(record, attempts, asked, same_failure=False)
        if any_text < 2 * limit:
            return False
        said = f"the last {any_text} attempts all crashed"
        self._fail_crashed(record, said, any_text, last, CRASHING_REASON)
        return True

    def _fail_crashed(
        self, record: TaskRecord, said: str, count: int, last: AttemptRecord, notice: str
    ) -> None:
        reason = f"{said}; the report has it.{QUOTE_INTRO}{quoted(last.detail)}"
        used = record.infrastructure_retries + 1
        self._move(record, TaskState.FAILED, reason, infrastructure_retries=used, blocker=reason)
        self._tell(record.task_id, count, notice)

    def _tell(self, task_id: str, count: int, reason: str = NOTICE_REASON) -> None:
        notice = Notice(self.run_id, task_id, reason, count, self.clock())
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

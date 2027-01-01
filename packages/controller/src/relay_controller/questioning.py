"""The steps of a session that put questions to the owner and carry their answers back."""

import sys
from datetime import timedelta

from relay_controller import feedback
from relay_controller.held import deadline_with
from relay_controller.held_out import FAILED_PREFIX, read_scanned, try_matches
from relay_controller.kept import SETTLED, awaiting_checks, unchecked
from relay_controller.questions import (
    DROPPED,
    ESCALATED_REPEAT,
    KEPT_NOTE,
    STOPPED_CLOSED,
    STOPPED_CLOSER,
    ask,
    blocked_question,
    owner_questions,
    resumable_tasks,
    stuck_question,
)
from relay_controller.session import Session
from relay_controller.worker import Answered
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import Question, about_run, drops
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, CheckRecord, TaskRecord
from relay_store import held_view
from relay_store.errors import AlreadyAnsweredError, DamagedQuestionError, StoreError

MAX_ASKS = 2


class Questioning(Session):
    def _held(self, task_id: str | None = None) -> list[Question]:
        """Every question of the run, or those of one task, which a question about the run is
        not, though it is filed under one."""
        found = self.records.questions(self.run_id)
        if task_id is None:
            return list(found)
        return [q for q in found if q.task_id == task_id and not about_run(q)]

    def _default_after(self) -> timedelta | None:
        hours = self.manifest.execution.answer_default_hours
        return None if hours is None else timedelta(hours=hours)

    def _answers(self, task_id: str) -> tuple[Answered, ...]:
        return feedback.answers(self._held(task_id))

    def _ask(self, found: list[Question]) -> None:
        ask(self.records, found)
        self.tally.asked()

    def _put_to_owner(self, record: TaskRecord, attempt: AttemptRecord, detail: str) -> None:
        """Store what an attempt that stopped for the owner asks, and block the task.

        The task fails instead when it has stopped to ask more than `MAX_ASKS` times on its tier.
        """
        attempts = self.records.attempts(self.run_id, record.task_id)
        if sum(feedback.asked(item) for item in attempts if item.rung == record.rung) > MAX_ASKS:
            reason = (
                f"the worker asked {MAX_ASKS} times and could not go on"
                f"{self._ran(record)}: {detail}"
            )
            self._move(record, TaskState.FAILED, reason, blocker=reason)
            return
        self._ask(owner_questions(attempt, self.clock(), self._default_after()))
        self._block(record, detail)

    def _block(self, record: TaskRecord, detail: str) -> None:
        """Block the task, with a question of the controller's if nothing asks the owner yet."""
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            self._ask([blocked_question(record, detail, held, self.clock())])
        super()._block(record, detail)

    def _held_output(self, attempt: AttemptRecord) -> dict[str, list[str]]:
        """What the owner may see of each held-out check the attempt failed, by check id.

        The failing test names, when the check's files let them be read, else the lines of the
        check's log the feedback pattern matches. The log is read from the run's scratch."""
        shown: dict[str, list[str]] = {}
        for check in attempt.checks:
            if not check.held_out or check.outcome is not CheckOutcome.FAILED:
                continue
            names = [line for line in check.detail.splitlines() if line.startswith(FAILED_PREFIX)]
            lines = names or self._matched(check)
            if lines:
                shown[check.check_id] = lines
        return shown

    def _matched(self, check: CheckRecord) -> list[str]:
        pattern = self._checks([check.check_id])[0].feedback_pattern
        if pattern is None or check.output is None:
            return []
        log = self.directory / check.output
        try:
            if not log.is_file() or log.is_symlink():
                return []
            found = try_matches(pattern, read_scanned(log))
        except OSError:
            return []
        return [] if found is None else found[0]

    def _keep_held(self, attempt: AttemptRecord) -> bool:
        """Store the owner-only detail of the attempt's failed held-out checks, if it has any."""
        shown = held_view.summarised(self._held_output(attempt))
        if not shown:
            return False
        try:
            self.bundles.keep_held(self.run_id, attempt.attempt_id, held_view.encoded(shown))
        except (StoreError, OSError) as error:
            print(
                f"run {self.run_id}: the held-out detail of attempt {attempt.attempt_id} "
                f"was not kept: {error}",
                file=sys.stderr,
            )
            return False
        return True

    def _retry_semantic(self, record: TaskRecord, detail: str) -> None:
        """Ask the owner when an attempt failed what the one before it did, else retry.

        The one before is the last earlier attempt that reached a verdict. Attempts that
        crashed or could not be checked are passed over, and an attempt that asked the owner
        ends the search. A task that can escalate, and whose pool has room, moves to the dearer
        tier instead of asking.
        """
        record = record.model_copy(update={"base_cuts": 0})
        attempts = self.records.attempts(self.run_id, record.task_id)
        used = record.semantic_attempts + 1
        earlier = feedback.earlier_failure(attempts) if attempts else None
        if (
            earlier is None
            or used >= self._limit(record)
            or not feedback.repeats(earlier, attempts[-1])
        ):
            super()._retry_semantic(record, detail)
            return
        latest = attempts[-1]
        reason = f"attempt {latest.number} failed what attempt {earlier.number} did"
        found = self._escalation(record)
        short = None if found is None else self._pool_short(found)
        if found is not None and short is None:
            self._escalate(record, found, reason)
            return
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            note = ESCALATED_REPEAT if record.rung else f"{short.capitalize()}." if short else ""
            self._ask(
                [
                    stuck_question(
                        record,
                        earlier,
                        latest,
                        held,
                        self.clock(),
                        note,
                        self._default_after(),
                        self._keep_held(latest),
                    )
                ]
            )
        self._move(record, TaskState.BLOCKED, reason, semantic_attempts=used, blocker=reason)

    def _block_kept(self, record: TaskRecord, detail: str) -> None:
        """Block a task whose kept candidate cannot be checked, asking what trying again means."""
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            asked = blocked_question(record, detail, held, self.clock(), tail=KEPT_NOTE)
            self._ask([asked])
        Session._block(self, record, detail)

    def _settle_kept(self, task_id: str, why: str) -> None:
        """End the open attempt of a kept candidate that will not be checked."""
        for attempt in self.records.attempts(self.run_id, task_id):
            if unchecked(attempt):
                self._move(attempt, AttemptState.CANCELLED, f"{why}; {SETTLED}")

    def _resume(self) -> None:
        """Queue a waiting run and take its answered tasks back to work.

        The run moves first, with its deadline derived again from every wait on the owner, so a
        crash leaves a run the next call can finish. The task step repeats from any state the
        run is in.
        """
        if self.record.state is RunState.NEEDS_INPUT:
            now = self.clock()
            deadline = deadline_with(
                self.record.submitted_at,
                self.manifest.execution.deadline_hours,
                self._held(),
                now,
                self._holds(now),
            )
            self._move_run(
                RunState.QUEUED,
                "the owner answered; the time waited does not count against the deadline",
                deadline_at=deadline,
            )
        if self.record.state in (RunState.QUEUED, RunState.RUNNING):
            self._resume_tasks()

    def _close_open(self, task_id: str) -> None:
        """Answer, as the controller, the questions of a stopped task that are still open, so
        none counts as waiting on the owner."""
        for question in self._held(task_id):
            if question.pending:
                try:
                    self.records.answer_question(
                        question, STOPPED_CLOSED, STOPPED_CLOSER, self.clock()
                    )
                except (AlreadyAnsweredError, DamagedQuestionError):
                    continue

    def _resume_tasks(self) -> None:
        """Move each blocked task whose questions are all answered to ready, or fail it."""
        _, resumable, _ = resumable_tasks(self.records, self.run_id)
        if not resumable:
            return
        self.tally.asked()
        tasks = self._tasks()
        for task_id in resumable:
            if any(drops(question) for question in self._held(task_id)):
                self._close_open(task_id)
                self._settle_kept(task_id, DROPPED)
                self._move(tasks[task_id], TaskState.FAILED, DROPPED, blocker=DROPPED)
            else:
                task = tasks[task_id]
                attempts = self.records.attempts(self.run_id, task_id)
                retries = 0 if awaiting_checks(task, attempts) else task.infrastructure_retries
                self._move(
                    task,
                    TaskState.READY,
                    "every question on it was answered",
                    infrastructure_retries=retries,
                    base_cuts=0,
                )

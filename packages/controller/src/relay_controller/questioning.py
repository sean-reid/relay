"""The steps of a session that put questions to the owner and carry their answers back."""

from datetime import timedelta

from relay_controller import feedback
from relay_controller.questions import (
    blocked_question,
    dropped,
    owner_questions,
    stuck_question,
    workability,
)
from relay_controller.session import Session
from relay_controller.worker import Answered
from relay_domain.questions import Question
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord

DROPPED = "the owner dropped the task"


class Questioning(Session):
    def _held(self, task_id: str | None = None) -> list[Question]:
        found = self.records.questions(self.run_id)
        return [q for q in found if task_id is None or q.task_id == task_id]

    def _answers(self, task_id: str) -> tuple[Answered, ...]:
        return feedback.answers(self._held(task_id))

    def _ask(self, found: list[Question]) -> None:
        self.records.ask(found)
        self.tally.asked()

    def _ask_owner(self, attempt: AttemptRecord) -> None:
        """Record the questions of an attempt that stopped for the owner."""
        self._ask(owner_questions(attempt, self.clock()))

    def _block(self, record: TaskRecord, detail: str) -> None:
        """Block the task, with a question of the controller's if nothing asks the owner yet."""
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            self._ask([blocked_question(record, detail, held, self.clock())])
        super()._block(record, detail)

    def _retry_semantic(self, record: TaskRecord, detail: str) -> None:
        """Ask the owner when an attempt failed what the one before it did, else retry."""
        attempts = self.records.attempts(self.run_id, record.task_id)
        limit = self.manifest.execution.max_semantic_attempts_per_task
        used = record.semantic_attempts + 1
        repeated = len(attempts) >= 2 and feedback.repeats(attempts[-2], attempts[-1])
        if not repeated or used >= limit:
            super()._retry_semantic(record, detail)
            return
        earlier, latest = attempts[-2], attempts[-1]
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            self._ask([stuck_question(record, earlier, latest, held, self.clock())])
        reason = f"attempt {latest.number} failed what attempt {earlier.number} did"
        self._move(record, TaskState.BLOCKED, reason, semantic_attempts=used, blocker=reason)

    def _resume(self) -> None:
        """Take the blocked tasks whose questions are answered back to work, and queue the run.

        The time the run waited is added to its deadline.
        """
        if self.record.state is not RunState.NEEDS_INPUT:
            return
        found = workability(self.records, self.record)
        self.tally.asked()
        tasks = self._tasks()
        for task_id in found.resumable:
            record = tasks[task_id]
            if any(dropped(question) for question in self._held(task_id)):
                self._move(record, TaskState.FAILED, DROPPED, blocker=DROPPED)
            else:
                self._move(record, TaskState.READY, "every question on it was answered")
        now = self.clock()
        waited = max(now - self.record.updated_at, timedelta(0))
        self._move_run(
            RunState.QUEUED,
            "the owner answered; the time waited is added to the deadline",
            deadline_at=self.record.deadline_at + waited,
        )

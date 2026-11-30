"""The steps that end a carry early: the caller's pace, and a run past its deadline."""

from collections.abc import Iterable
from datetime import datetime

from relay_controller.session import Session
from relay_domain.deadlines import expired
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState, is_terminal
from relay_domain.tasks import TaskRecord

DEADLINE = "the run passed its deadline"
CLOSER = Actor(kind=ActorKind.CONTROLLER, id="deadline")
CLOSED = (
    "The controller closed this question because the run passed its deadline. "
    "The owner did not answer it."
)
EXPIRING = (RunState.QUEUED, RunState.RUNNING)


def stop_begun(tasks: Iterable[TaskRecord]) -> bool:
    """Whether a stop for the deadline has begun: a task cancelled with the deadline as blocker."""
    return any(task.state is TaskState.CANCELLED and task.blocker == DEADLINE for task in tasks)


def past_deadline(run: RunRecord, hours: int, questions: Iterable[Question], now: datetime) -> bool:
    """Whether a queued or running run is past its deadline, counted from the questions it holds."""
    return run.state in EXPIRING and expired(run.submitted_at, hours, questions, now)


def stop_due(
    run: RunRecord,
    hours: int,
    tasks: Iterable[TaskRecord],
    questions: Iterable[Question],
    now: datetime,
) -> bool:
    """Whether a carry of the run would stop it for its deadline."""
    return stop_begun(tasks) or past_deadline(run, hours, questions, now)


class Stopping(Session):
    def _paused(self) -> bool:
        """Whether the caller wants this carry to end before the next attempt starts."""
        return self.pace is not None and self.pace(self.record)

    def _stopped_for_deadline(self) -> bool:
        """Whether a stop for the deadline has begun, which a rerun finishes without asking again."""
        return stop_begun(self._tasks().values())

    def _past_deadline(self) -> bool:
        return past_deadline(
            self.record,
            self.manifest.execution.deadline_hours,
            self.records.questions(self.run_id),
            self.clock(),
        )

    def _stop_for_deadline(self) -> None:
        """Cancel every task that is not accepted or finished, and close the questions they held."""
        for record in self._tasks().values():
            if record.state is not TaskState.ACCEPTED and not is_terminal(record.state):
                self._move(record, TaskState.CANCELLED, DEADLINE, blocker=DEADLINE)
        self._close_questions()

    def _close_questions(self) -> None:
        """A damaged question neither holds the clock nor is closed by the stop."""
        cancelled = {
            task.task_id
            for task in self._tasks().values()
            if task.state is TaskState.CANCELLED and task.blocker == DEADLINE
        }
        for question in self.records.questions(self.run_id):
            if question.pending and question.task_id in cancelled:
                self.records.answer_question(question, CLOSED, CLOSER, self.clock())

    def _reason_ended(self, failed: list[str]) -> str:
        reason = f"failed tasks: {', '.join(failed)}"
        if not self._stopped_for_deadline():
            return reason
        return f"{DEADLINE}; {reason}" if failed else DEADLINE

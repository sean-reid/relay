"""The steps that end a carry early: the caller's pace, and a run past its deadline."""

from collections.abc import Iterable
from datetime import datetime

from relay_controller.closing import cancel_tasks, close_questions
from relay_controller.control import CONTROLLER
from relay_controller.held import Held, passed
from relay_controller.session import Session
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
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


class Stopping(Session):
    def _paused(self) -> bool:
        """Whether the caller wants this carry to end before the next attempt starts."""
        return self.pace is not None and self.pace(self.record)

    def _stopped_for_deadline(self) -> bool:
        """Whether a stop for the deadline has begun, which a rerun finishes without asking again."""
        return stop_begun(self._tasks().values())

    def _past_deadline(self) -> bool:
        now = self.clock()
        return past_deadline(
            self.record,
            self.manifest.execution.deadline_hours,
            self.records.questions(self.run_id),
            now,
            self._holds(now),
        )

    def _stop_for_deadline(self) -> None:
        """Cancel every task that is not accepted or finished, and close the questions they held."""
        cancel_tasks(self.records, self.run_id, DEADLINE, CONTROLLER, self.clock, self._task_moved)
        self._close_questions()

    def _task_moved(self, record: TaskRecord) -> None:
        self.tally.moved_task(record)
        self._summarise()

    def _close_questions(self) -> None:
        close_questions(self.records, self.run_id, DEADLINE, CLOSED, CLOSER, self.clock)

    def _reason_ended(self, failed: list[str]) -> str:
        reason = f"failed tasks: {', '.join(failed)}"
        if not self._stopped_for_deadline():
            return reason
        return f"{DEADLINE}; {reason}" if failed else DEADLINE

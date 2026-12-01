"""The steps that end a carry early: the caller's pace, and a run past its deadline."""

from relay_controller.closing import cancel_tasks, close_questions
from relay_controller.control import CONTROLLER
from relay_controller.session import Session
from relay_domain.deadline_stop import DEADLINE as DEADLINE
from relay_domain.deadline_stop import EXPIRING as EXPIRING
from relay_domain.deadline_stop import past_deadline as past_deadline
from relay_domain.deadline_stop import stop_begun as stop_begun
from relay_domain.deadline_stop import stop_due as stop_due
from relay_domain.events import Actor, ActorKind
from relay_domain.tasks import TaskRecord

CLOSER = Actor(kind=ActorKind.CONTROLLER, id="deadline")
CLOSED = (
    "The controller closed this question because the run passed its deadline. "
    "The owner did not answer it."
)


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

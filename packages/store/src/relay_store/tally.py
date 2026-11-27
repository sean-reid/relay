"""What a controller session knows of its run, kept so each save costs a fixed number of requests."""

from datetime import datetime

from relay_domain.money import to_nanos
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.evidence import EvidenceStore, parse
from relay_store.records import Records
from relay_store.summary import build, last_rationale, nanos_of, settled_nanos

OPEN = (AttemptState.CLAIMED, AttemptState.RUNNING)


class Tally:
    """The task records, the settled cost per attempt, and the run, as one session has seen them.

    `rebuild` reads everything once. After it, a task or run the session moved is taken as it
    comes back from the store, and an attempt's evidence is read once when the attempt ends.
    """

    def __init__(self, records: Records, evidence: EvidenceStore, run: RunRecord) -> None:
        self.records = records
        self.evidence = evidence
        self.run = run
        self.rationale: str | None = None
        self.tasks: dict[str, TaskRecord] = {}
        self.settled: dict[str, int] = {}
        self.carried = 0
        self.stamp: datetime = run.updated_at
        self.started = False

    def rebuild(self) -> str | None:
        """Read the run, its tasks, its attempts, and its evidence. None, or the type of what
        stopped the evidence being read, in which case the spend is the last saved one."""
        run_id = self.run.run_id
        self.run = self.records.run(run_id)
        self.tasks = {task.task_id: task for task in self.records.tasks(run_id)}
        attempts = [
            attempt for task_id in self.tasks for attempt in self.records.attempts(run_id, task_id)
        ]
        self.stamp = max(
            [self.run.updated_at, *(t.updated_at for t in self.tasks.values())]
            + [attempt.updated_at for attempt in attempts]
        )
        self.rationale = None
        self.started = True
        try:
            found = settled_nanos(self.evidence, run_id, attempts)
            self.settled = {
                attempt.attempt_id: found[attempt.attempt_id]
                for attempt in attempts
                if attempt.state not in OPEN
            }
            self.carried = 0
        except Exception as error:
            last = self.records.summaries([run_id]).get(run_id)
            self.settled = {}
            self.carried = 0 if last is None else to_nanos(last.settled_usd)
            return type(error).__name__
        return None

    def moved_task(self, task: TaskRecord) -> None:
        self.tasks[task.task_id] = task
        self.stamp = max(self.stamp, task.updated_at)

    def moved_run(self, run: RunRecord, rationale: str) -> None:
        self.run = run
        self.rationale = rationale
        self.stamp = max(self.stamp, run.updated_at)

    def moved_attempt(self, attempt: AttemptRecord) -> None:
        self.stamp = max(self.stamp, attempt.updated_at)

    def knows(self, attempt: AttemptRecord) -> bool:
        return attempt.attempt_id in self.settled

    def ended(self, attempt: AttemptRecord) -> None:
        """Read the attempt's evidence, once. A read that fails raises and is tried again at the
        attempt's next move."""
        if attempt.attempt_id in self.settled:
            return
        found = self.evidence.read_one(attempt.run_id, attempt.task_id, attempt.attempt_id)
        self.settled[attempt.attempt_id] = (
            0 if found is None or found.body is None else nanos_of(parse(found.body))
        )

    def summary(self) -> RunSummary:
        return build(
            self.run.run_id,
            self.run.state,
            self.tasks.values(),
            self.carried + sum(self.settled.values()),
            self.stamp,
            lambda: self.rationale or last_rationale(self.records, self.run.run_id, self.run.state),
        )

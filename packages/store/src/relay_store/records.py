"""The record operations the file store and the DynamoDB store both implement."""

from datetime import datetime
from typing import Protocol

from relay_domain.events import Actor, Event
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord


class Records(Protocol):
    """Runs, tasks, attempts, the candidate, and events.

    `run` takes a full run id; resolving a prefix is the caller's job, though `LocalStore`
    still accepts a unique one. `submit` is not here because it needs the inputs side.
    The DynamoDB store refuses attempt numbers over 999999; the file store does not.
    """

    def existing(self, key: str, content_sha256: str) -> RunRecord | None: ...

    def run(self, run_id: str, /) -> RunRecord: ...

    def events(self, run_id: str) -> tuple[Event, ...]: ...

    def create(self, record: TaskRecord | AttemptRecord) -> None: ...

    def advance[R: (RunRecord, TaskRecord, AttemptRecord)](
        self,
        record: R,
        target: RunState | TaskState | AttemptState,
        *,
        actor: Actor,
        at: datetime,
        rationale: str,
        evidence: tuple[str, ...] = (),
    ) -> R: ...

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]: ...

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]: ...

    def candidate(self, run_id: str) -> CandidateRecord | None: ...

    def save_candidate(self, record: CandidateRecord) -> None: ...

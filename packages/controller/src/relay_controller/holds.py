"""A hold a caller puts on a run's carry, and how long the loop honours it."""

from dataclasses import dataclass
from datetime import datetime

from relay_domain.deadlines import effective_deadline, expired
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.backend import Backend

__all__ = ["Hold", "deferred_until", "past_deadline"]

EXPIRING = (RunState.QUEUED, RunState.RUNNING)


@dataclass(frozen=True)
class Hold:
    """The loop does not carry the run before `until`, and says `reason` in its heartbeat."""

    reason: str
    until: datetime


def past_deadline(backend: Backend, run: RunRecord, now: datetime) -> bool:
    """Whether a queued or running run is past its deadline, which only a carry can act on."""
    if run.state not in EXPIRING:
        return False
    manifest = backend.inputs.manifest(run.input_revision)
    questions = backend.records.questions(run.run_id)
    return expired(run.submitted_at, manifest.execution.deadline_hours, questions, now)


def deferred_until(hold: Hold, backend: Backend, run: RunRecord, now: datetime) -> datetime:
    """When the loop looks at a held run again: the hold's end, or the deadline if it is sooner."""
    if run.state not in EXPIRING:
        return hold.until
    manifest = backend.inputs.manifest(run.input_revision)
    questions = backend.records.questions(run.run_id)
    deadline = effective_deadline(
        run.submitted_at, manifest.execution.deadline_hours, questions, now
    )
    return min(hold.until, deadline)

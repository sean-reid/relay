"""A hold a caller puts on a run's carry, and how long the loop honours it."""

from dataclasses import dataclass
from datetime import datetime

from relay_controller.held import deadline_with, hold_spans
from relay_controller.stopping import EXPIRING, stop_due
from relay_domain.control import StoreControl
from relay_domain.runs import RunRecord
from relay_store.backend import Backend

__all__ = ["Hold", "deferred_until", "stop_pending"]


@dataclass(frozen=True)
class Hold:
    """The loop does not carry the run before `until`, and says `reason` in its heartbeat.

    A run in verifying has no deadline and its combined check retries without limit, so a hold
    on it delays that check for as long as the hook says: hold it only for reasons that
    concern the check itself.
    """

    reason: str
    until: datetime


def stop_pending(
    backend: Backend, run: RunRecord, now: datetime, store: StoreControl | None
) -> bool:
    """Whether a carry would stop the run for its deadline, which no hold may delay.

    `store` is the store's control as the caller read it, None when it is damaged.
    """
    hours = backend.inputs.manifest(run.input_revision).execution.deadline_hours
    return stop_due(
        run,
        hours,
        backend.records.tasks(run.run_id),
        backend.records.questions(run.run_id),
        now,
        hold_spans(backend.records, run.run_id, store, now),
    )


def deferred_until(
    hold: Hold, backend: Backend, run: RunRecord, now: datetime, store: StoreControl | None
) -> datetime:
    """When the loop looks at a held run again: the hold's end, or the deadline if that comes
    first and is still ahead."""
    if run.state not in EXPIRING:
        return hold.until
    hours = backend.inputs.manifest(run.input_revision).execution.deadline_hours
    questions = backend.records.questions(run.run_id)
    held = hold_spans(backend.records, run.run_id, store, now)
    deadline = deadline_with(run.submitted_at, hours, questions, now, held)
    return deadline if now < deadline < hold.until else hold.until

"""The hints of the owner an attempt starts with."""

from collections.abc import Sequence
from datetime import datetime

from relay_domain.hints import Hint
from relay_store.errors import StoreError
from relay_store.records import Records

MAX_PER_ATTEMPT = 10


def unclaimed(records: Records, run_id: str, task_id: str) -> tuple[Hint, ...]:
    """The hints of the task not delivered yet, oldest first, at most `MAX_PER_ATTEMPT`."""
    found = [h for h in records.hints(run_id) if h.task_id == task_id and not h.delivered]
    return tuple(found[:MAX_PER_ATTEMPT])


def claim_hints(
    records: Records, hints: Sequence[Hint], attempt_id: str, at: datetime
) -> tuple[Hint, ...]:
    """Mark each hint as delivered to the attempt, after its worker ran. A hint the store would
    not mark stays undelivered and goes to the next attempt."""
    claimed: list[Hint] = []
    for hint in hints:
        try:
            done = records.deliver_hint(hint, attempt_id, at)
        except StoreError:
            continue
        if done is not None:
            claimed.append(done)
    return tuple(claimed)

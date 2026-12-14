"""The hints of the owner an attempt starts with."""

from datetime import datetime

from relay_store.records import Records

MAX_PER_ATTEMPT = 10


def deliver(
    records: Records, run_id: str, task_id: str, attempt_id: str, at: datetime
) -> tuple[str, ...]:
    """The text of each hint of the task not delivered yet, oldest first, each marked as
    delivered to the attempt. A hint another caller delivered first is left out."""
    waiting = [h for h in records.hints(run_id) if h.task_id == task_id and not h.delivered]
    sent = (records.deliver_hint(hint, attempt_id, at) for hint in waiting[:MAX_PER_ATTEMPT])
    return tuple(hint.text for hint in sent if hint is not None)

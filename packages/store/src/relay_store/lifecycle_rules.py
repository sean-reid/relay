"""What both stores decide the same way about the lifecycle record."""

from datetime import datetime
from typing import Any

from relay_domain.lifecycle import LifecycleRecord
from relay_store.errors import LifecycleTimeError
from relay_store.loop_lock import CLOCK_SKEW


def decide(stored: LifecycleRecord | None, at: datetime, **parts: Any) -> LifecycleRecord:
    """The record to store after a write dated `at` sets the named parts, None clearing one."""
    if stored is None:
        return LifecycleRecord(schema_version="1.0", version=0, written_at=at, **parts)
    if at < stored.written_at - CLOCK_SKEW:
        raise LifecycleTimeError(
            f"the lifecycle record was written at {stored.written_at.isoformat()}, "
            f"after {at.isoformat()}"
        )
    return stored.model_copy(
        update={**parts, "version": stored.version + 1, "written_at": max(at, stored.written_at)}
    )

"""What both stores decide the same way about the lifecycle record."""

from datetime import datetime
from typing import Any

from relay_domain.lifecycle import LifecycleRecord, Sleep
from relay_store.errors import LifecycleTimeError
from relay_store.loop_lock import CLOCK_SKEW

PARTS = ("sleep", "beat", "alert")


def decide(
    stored: LifecycleRecord | None, at: datetime, *, restart: bool = False, **parts: Any
) -> LifecycleRecord:
    """The record to store after a write dated `at` sets the named parts, None clearing one.

    A write dated more than `CLOCK_SKEW` before the stored `written_at` is refused, unless it is
    a `restart`, which sets `written_at` to `at` whatever it was. The whole record is validated.
    """
    if stored is not None and not restart and at < stored.written_at - CLOCK_SKEW:
        raise LifecycleTimeError(
            f"the lifecycle record was written at {stored.written_at.isoformat()}, "
            f"after {at.isoformat()}"
        )
    kept = {} if stored is None else {name: getattr(stored, name) for name in PARTS}
    merged = dict.fromkeys(PARTS) | kept | parts
    written = at if stored is None or restart else max(at, stored.written_at)
    return LifecycleRecord.model_validate(
        {
            "schema_version": "1.0",
            "version": 0 if stored is None else stored.version + 1,
            "written_at": written,
            **{name: None if part is None else part.model_dump() for name, part in merged.items()},
        }
    )


def require_near(sleep: Sleep, at: datetime) -> None:
    """Refuse a sleep dated further than `CLOCK_SKEW` from the call's own clock."""
    if abs(sleep.slept_at - at) > CLOCK_SKEW:
        raise LifecycleTimeError(
            f"the sleep is dated {sleep.slept_at.isoformat()}, not within "
            f"{int(CLOCK_SKEW.total_seconds())} seconds of {at.isoformat()}"
        )

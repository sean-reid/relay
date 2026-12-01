"""What the owner is told about the worker: one state and the facts that go with it.

It is read from the store's lifecycle record and store control alone. Nothing here names the
machine, its boot, or any free text.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from pydantic import model_validator

from relay_domain.base import Contract
from relay_domain.control import StoreControl
from relay_domain.events import UtcDatetime
from relay_domain.held import stored_month
from relay_domain.lifecycle import AlertKind, LifecycleRecord

BEAT_FRESH = timedelta(minutes=3)


class WorkerState(StrEnum):
    WORKING = "working"
    ASLEEP = "asleep"
    SILENT = "silent"
    NONE = "none"


class SleepReason(StrEnum):
    IDLE = "idle"
    MONTH = "month"
    OWNER = "owner"


class WorkerAlert(Contract):
    kind: AlertKind
    at: UtcDatetime


class WorkerStatus(Contract):
    """The worker's state, and only the facts that state has.

    `working` has `since` and may have `step`. `asleep` has `since` and `reason`, and `wake_at`
    when the loop named one. `silent` has `last_seen`. `none` has nothing. Any state may carry
    the `alert` the record holds.
    """

    state: WorkerState
    since: UtcDatetime | None = None
    step: str | None = None
    wake_at: UtcDatetime | None = None
    reason: SleepReason | None = None
    last_seen: UtcDatetime | None = None
    alert: WorkerAlert | None = None

    @model_validator(mode="after")
    def _facts(self) -> Self:
        allowed = {
            WorkerState.WORKING: {"since", "step"},
            WorkerState.ASLEEP: {"since", "wake_at", "reason"},
            WorkerState.SILENT: {"last_seen"},
            WorkerState.NONE: set(),
        }[self.state]
        required = {
            WorkerState.WORKING: {"since"},
            WorkerState.ASLEEP: {"since", "reason"},
            WorkerState.SILENT: {"last_seen"},
            WorkerState.NONE: set(),
        }[self.state]
        given = {
            name
            for name in ("since", "step", "wake_at", "reason", "last_seen")
            if getattr(self, name) is not None
        }
        if not required <= given <= allowed:
            raise ValueError(f"a {self.state.value} worker does not have {sorted(given)}")
        return self


def worker_status(
    record: LifecycleRecord | None, control: StoreControl | None, now: datetime
) -> WorkerStatus:
    """The state `record` and the store `control` show at `now`.

    A sleep record decides first. Without one, a beat newer than `BEAT_FRESH` that did not
    stop is `working`; any other beat is `silent`, including one that stopped for idle with no
    sleep written beside it. `control` is None when the store's control cannot be read.
    """
    alert = None if record is None or record.alert is None else _alert(record)
    if record is None or (record.sleep is None and record.beat is None):
        return WorkerStatus(state=WorkerState.NONE, alert=alert)
    if record.sleep is not None:
        sleep = record.sleep
        return WorkerStatus(
            state=WorkerState.ASLEEP,
            since=sleep.slept_at,
            wake_at=sleep.wake_at,
            reason=_reason(record, control, now),
            alert=alert,
        )
    beat = record.beat
    assert beat is not None
    if beat.stopped is None and now - beat.at <= BEAT_FRESH:
        return WorkerStatus(
            state=WorkerState.WORKING, since=beat.started_at, step=beat.step, alert=alert
        )
    return WorkerStatus(state=WorkerState.SILENT, last_seen=beat.at, alert=alert)


def _alert(record: LifecycleRecord) -> WorkerAlert:
    assert record.alert is not None
    return WorkerAlert(kind=record.alert.kind, at=record.alert.at)


def _reason(record: LifecycleRecord, control: StoreControl | None, now: datetime) -> SleepReason:
    """`month` while the store is held for the month's limit, `owner` when the loop named no
    wake time and left runs parked or the store is held, else `idle`."""
    sleep = record.sleep
    assert sleep is not None
    if stored_month(control).holding(now):
        return SleepReason.MONTH
    held = control is None or control.paused
    if sleep.wake_at is None and (sleep.parked or held):
        return SleepReason.OWNER
    return SleepReason.IDLE

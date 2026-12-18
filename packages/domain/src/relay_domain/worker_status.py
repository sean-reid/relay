"""What the owner is told about the worker: one state and the facts that go with it.

It is read from the store's lifecycle record, store control and last start request. Nothing here
names the machine, its boot, or any free text.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.control import StoreControl
from relay_domain.events import UtcDatetime
from relay_domain.held import stored_month
from relay_domain.lifecycle import AlertKind, Beat, LifecycleRecord, Sleep, Stopped, Why
from relay_domain.running_slots import RunningSlot, RunningSlots, SlotWait, current_slots
from relay_domain.start_request import START_KEPT, START_LATE, StartRequest

BEAT_FRESH = timedelta(minutes=3)
POWER_OFF_BEATS = timedelta(minutes=10)


class WorkerState(StrEnum):
    STARTING = "starting"
    WORKING = "working"
    ASLEEP = "asleep"
    SILENT = "silent"
    NONE = "none"


class SleepReason(StrEnum):
    IDLE = "idle"
    MONTH = "month"
    OWNER = "owner"
    DAMAGED = "damaged"


class WorkerAlert(Contract):
    kind: AlertKind
    at: UtcDatetime


class WorkerStatus(Contract):
    """The worker's state, and only the facts that state has.

    `starting` has `since`, the time EC2 accepted the start, and `late`, whether the function
    would count the start as failed by now. `working` has `since` and may have `step`. `asleep`
    has `since` and `reason`, and `wake_at` when the loop named one. `silent` has `last_seen`.
    `none` has nothing. Any state may carry the `alert` the record holds. `late` is left out of
    the answer for every state but `starting`. A `working` worker also has the `slots` its steps
    run in and the runs `waiting` for one, each left out of the answer when empty.
    """

    state: WorkerState
    since: UtcDatetime | None = None
    step: str | None = None
    wake_at: UtcDatetime | None = None
    reason: SleepReason | None = None
    last_seen: UtcDatetime | None = None
    late: bool | None = Field(default=None, exclude_if=lambda late: late is None)
    alert: WorkerAlert | None = None
    slots: tuple[RunningSlot, ...] = Field(default=(), exclude_if=lambda slots: not slots)
    waiting: tuple[SlotWait, ...] = Field(default=(), exclude_if=lambda waiting: not waiting)

    @model_validator(mode="after")
    def _facts(self) -> Self:
        allowed = {
            WorkerState.STARTING: {"since", "late"},
            WorkerState.WORKING: {"since", "step"},
            WorkerState.ASLEEP: {"since", "wake_at", "reason"},
            WorkerState.SILENT: {"last_seen"},
            WorkerState.NONE: set(),
        }[self.state]
        required = {
            WorkerState.STARTING: {"since", "late"},
            WorkerState.WORKING: {"since"},
            WorkerState.ASLEEP: {"since", "reason"},
            WorkerState.SILENT: {"last_seen"},
            WorkerState.NONE: set(),
        }[self.state]
        given = {
            name
            for name in ("since", "step", "wake_at", "reason", "last_seen", "late")
            if getattr(self, name) is not None
        }
        if (self.slots or self.waiting) and self.state is not WorkerState.WORKING:
            raise ValueError(f"a {self.state.value} worker has no slots")
        if not required <= given <= allowed:
            raise ValueError(f"a {self.state.value} worker does not have {sorted(given)}")
        return self


def worker_status(
    record: LifecycleRecord | None,
    control: StoreControl | None,
    now: datetime,
    start: StartRequest | None = None,
    listed: RunningSlots | None = None,
) -> WorkerStatus:
    """The state `record`, the store `control` and the last `start` request show at `now`.

    A start accepted less than `START_KEPT` ago, after the latest beat and the latest sleep, is
    `starting` until a beat newer than it arrives, and `late` once `START_LATE` has passed; a
    request dated the same instant as a beat or a sleep is not newer than it. Otherwise a beat
    newer than `BEAT_FRESH` that did not stop is `working` when there is no sleep record, when the
    loop that wrote it started after the sleep, or when it is more than `POWER_OFF_BEATS` after
    the sleep: the beat timer's last writes while the machine powers off come within a minute or
    two of the sleep, and a loop that kept running after a sleep it could not take back goes on
    beating. With no `working`, a sleep record is `asleep`. With no sleep record, a beat that
    stopped for idle and is newer than `BEAT_FRESH` is `asleep` for idle, since the loop writes
    the sleep record just after it; any other beat is `silent`. `control` is None when the store's
    control cannot be read. A `working` worker lists `listed` as far as `current_slots` counts it,
    taking the loop's start as the boot.
    """
    shown = record is not None and record.alert is not None and not record.alert.silent
    alert = _alert(record) if record is not None and shown else None
    beat = None if record is None else record.beat
    sleep = None if record is None else record.sleep
    if start is not None and now - start.requested_at < START_KEPT and _pending(start, beat, sleep):
        return WorkerStatus(
            state=WorkerState.STARTING,
            since=start.requested_at,
            late=now - start.requested_at > START_LATE,
            alert=alert,
        )
    if record is None or (sleep is None and beat is None):
        return WorkerStatus(state=WorkerState.NONE, alert=alert)
    fresh = beat is not None and now - beat.at < BEAT_FRESH
    live = beat is not None and fresh and beat.stopped is None
    if beat is not None and live and (sleep is None or _after(beat, sleep)):
        current = current_slots(beat.started_at, record, listed, now)
        return WorkerStatus(
            state=WorkerState.WORKING,
            since=beat.started_at,
            step=beat.step,
            alert=alert,
            slots=() if current is None else current.slots,
            waiting=() if current is None else current.waiting,
        )
    if sleep is not None:
        return WorkerStatus(
            state=WorkerState.ASLEEP,
            since=sleep.slept_at,
            wake_at=sleep.wake_at,
            reason=_reason(record, control, now),
            alert=alert,
        )
    assert beat is not None
    if fresh and beat.stopped is Stopped.IDLE:
        return WorkerStatus(
            state=WorkerState.ASLEEP, since=beat.at, reason=SleepReason.IDLE, alert=alert
        )
    return WorkerStatus(state=WorkerState.SILENT, last_seen=beat.at, alert=alert)


def _after(beat: Beat, sleep: Sleep) -> bool:
    """Whether `beat` is the loop's own after `sleep`, not a last beat of the one that slept."""
    return beat.started_at > sleep.slept_at or beat.at - sleep.slept_at > POWER_OFF_BEATS


def _pending(start: StartRequest, beat: Beat | None, sleep: Sleep | None) -> bool:
    """Whether nothing the loop wrote is newer than the start."""
    return (beat is None or beat.at < start.requested_at) and (
        sleep is None or sleep.slept_at < start.requested_at
    )


def _alert(record: LifecycleRecord) -> WorkerAlert:
    assert record.alert is not None
    return WorkerAlert(kind=record.alert.kind, at=record.alert.at)


def _reason(record: LifecycleRecord, control: StoreControl | None, now: datetime) -> SleepReason:
    """`month` while the store is held for the month's limit, `damaged` when the loop named no
    wake time and every run it left parked is damaged, `owner` when it named none and left other
    runs parked or the store is held, else `idle`."""
    sleep = record.sleep
    assert sleep is not None
    if stored_month(control).holding(now):
        return SleepReason.MONTH
    held = control is None or control.paused
    damaged = bool(sleep.parked) and all(entry.why is Why.DAMAGED for entry in sleep.parked)
    if sleep.wake_at is None and damaged and not held:
        return SleepReason.DAMAGED
    if sleep.wake_at is None and (sleep.parked or held):
        return SleepReason.OWNER
    return SleepReason.IDLE

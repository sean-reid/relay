"""The loop's lifecycle record: when it slept and what it parked, its heartbeat, the last alert.

Nothing here is free text from a run: ids, times, closed enums, and short pattern-checked strings.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId
from relay_domain.money import Usd

PARKED_LIMIT = 500
DROPPED_LIMIT = 1_000_000
SLOT_LIMIT = 16
SLOT_SECONDS_LIMIT = 48 * 3600.0
DAMAGED_CAP = timedelta(hours=24)
SILENT_KEY = "update_unknown_once:"
RUN_ID_LENGTH = 64
HOST_PATTERN = r"^[A-Za-z0-9_-]{1,63}$"
STEP_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
KEY_PATTERN = r"^[A-Za-z0-9_.:-]{1,96}$"
RELEASE_PATTERN = r"^(?:[0-9a-f]{7,40}|v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]{1,32})?)$"


class Why(StrEnum):
    BACKOFF = "backoff"
    WORKSPACE = "workspace"
    HOLD = "hold"
    DAMAGED = "damaged"


class HostUpdate(StrEnum):
    OK = "ok"
    OS_FAILED = "os_failed"
    CODE_FAILED = "code_failed"
    UNKNOWN = "unknown"


class Stopped(StrEnum):
    REQUEST = "request"
    IDLE = "idle"


class AlertKind(StrEnum):
    NO_HEARTBEAT = "no_heartbeat"
    START_FAILED = "start_failed"
    UPDATE_FAILED = "update_failed"
    DROPPED_NOTICES = "dropped_notices"


class Parked(Contract):
    """A run the loop left alone, at the run record's `version` of that moment.

    A `damaged` run whose record could not be read has no version, and only such a run.
    """

    run_id: RunId = Field(max_length=RUN_ID_LENGTH)
    version: int | None = Field(ge=0)
    why: Why

    @model_validator(mode="after")
    def _versioned(self) -> Self:
        if self.version is None and self.why is not Why.DAMAGED:
            raise ValueError("only a damaged run can have no version")
        return self


class Sleep(Contract):
    """The loop's last act before it stops. A `wake_at` of None means only when the owner acts.

    `dropped_notices` counts the notices the loop process gave up on; it is left out of the
    stored record when zero, so a record that dropped none loads in every release.
    """

    slept_at: UtcDatetime
    wake_at: UtcDatetime | None
    cutover_at: UtcDatetime
    parked: tuple[Parked, ...] = Field(max_length=PARKED_LIMIT)
    release: str = Field(pattern=RELEASE_PATTERN)
    limit_usd: Usd
    status: int = Field(ge=0, le=255)
    host_update: HostUpdate
    dropped_notices: int = Field(default=0, ge=0, le=DROPPED_LIMIT, exclude_if=lambda n: n == 0)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.wake_at is not None and self.wake_at < self.slept_at:
            raise ValueError("the loop wakes after it sleeps")
        if len({parked.run_id for parked in self.parked}) != len(self.parked):
            raise ValueError("a run is parked once")
        return self


class RunningSlot(Contract):
    """A step running in a slot: its run, its step, when it began, and how long it may take."""

    run_id: RunId = Field(max_length=RUN_ID_LENGTH)
    step: str = Field(pattern=STEP_PATTERN)
    started_at: UtcDatetime
    limit_seconds: float = Field(gt=0, le=SLOT_SECONDS_LIMIT, allow_inf_nan=False)

    def overdue_since(self, grace: timedelta) -> datetime:
        """When the step passed its limit and `grace`."""
        return self.started_at + timedelta(seconds=self.limit_seconds) + grace


class Beat(Contract):
    """The loop is alive at `at`, on `host`, in `step` when it is in one.

    `started_at`, `cycle`, and `boot` name the loop process and its place in its run, so a
    stale beat is told from a restarted loop. `slots` lists the steps running in slots, oldest
    first; it is left out of the stored record when empty, so a beat with none loads in every
    release.
    """

    at: UtcDatetime
    host: str = Field(pattern=HOST_PATTERN)
    started_at: UtcDatetime
    cycle: int = Field(ge=0)
    boot: str | None = Field(default=None, pattern=HOST_PATTERN)
    step: str | None = Field(default=None, pattern=STEP_PATTERN)
    stopped: Stopped | None = None
    slots: tuple[RunningSlot, ...] = Field(
        default=(), max_length=SLOT_LIMIT, exclude_if=lambda slots: not slots
    )

    @model_validator(mode="after")
    def _one_each(self) -> Self:
        if len({slot.run_id for slot in self.slots}) != len(self.slots):
            raise ValueError("a run has one step in a slot")
        return self


class Alert(Contract):
    """What the starter last alerted about; `key` names the condition so it is sent once."""

    kind: AlertKind
    at: UtcDatetime
    key: str = Field(pattern=KEY_PATTERN)

    @property
    def silent(self) -> bool:
        """Whether the alert only remembers a fact for the starter and tells the owner nothing."""
        return self.key.startswith(SILENT_KEY)


class LifecycleRecord(Contract):
    """The store's one lifecycle record. `version` counts writes, starting at 0."""

    schema_version: Literal["1.0"]
    version: int = Field(ge=0)
    sleep: Sleep | None = None
    beat: Beat | None = None
    alert: Alert | None = None
    written_at: UtcDatetime


def still_parked(
    parked: Parked,
    sleep: Sleep,
    *,
    run_version: int | None,
    newest_owner_act: datetime | None,
    now: datetime,
    cap: timedelta,
) -> bool:
    """Whether the starter treats `parked` as nothing to do.

    A damaged run stays parked while the run is at the recorded version, no owner act for it is
    at or after the sleep, and `now` is at or after the sleep and before the sleep plus
    `DAMAGED_CAP`; its wake time is not looked at, and `cap` does not apply. Any other run stays
    parked only while all hold: the run is at the recorded version, no owner act for it
    is at or after the sleep, `now` is at or after the sleep and before `wake_at` when there is
    one, and `now` is before the sleep plus `cap`. Every boundary errs toward starting the
    machine: an act at the sleep, a `now` at `wake_at` or at the cap, and a `now` before the
    sleep are all not parked. A naive time or a `cap` of zero or less is a `ValueError`.
    """
    for name, value in (("now", now), ("newest_owner_act", newest_owner_act)):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError(f"{name} must be timezone-aware")
    if cap <= timedelta(0):
        raise ValueError("cap must be more than zero")
    if parked.why is Why.DAMAGED:
        return (
            run_version == parked.version
            and (newest_owner_act is None or newest_owner_act < sleep.slept_at)
            and sleep.slept_at <= now < sleep.slept_at + DAMAGED_CAP
        )
    return (
        run_version == parked.version
        and (newest_owner_act is None or newest_owner_act < sleep.slept_at)
        and sleep.slept_at <= now
        and (sleep.wake_at is None or now < sleep.wake_at)
        and now < sleep.slept_at + cap
    )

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
HOST_PATTERN = r"^[A-Za-z0-9_-]{1,63}$"
STEP_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
KEY_PATTERN = r"^[A-Za-z0-9_.:-]{1,96}$"
RELEASE_PATTERN = r"^(?:[0-9a-f]{7,40}|v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]{1,32})?)$"


class Why(StrEnum):
    BACKOFF = "backoff"
    WORKSPACE = "workspace"
    HOLD = "hold"


class HostUpdate(StrEnum):
    OK = "ok"
    OS_FAILED = "os_failed"
    CODE_FAILED = "code_failed"


class Stopped(StrEnum):
    REQUEST = "request"
    IDLE = "idle"


class AlertKind(StrEnum):
    NO_HEARTBEAT = "no_heartbeat"
    START_FAILED = "start_failed"
    UPDATE_FAILED = "update_failed"


class Parked(Contract):
    """A run the loop left alone, at the run record's `version` of that moment."""

    run_id: RunId
    version: int = Field(ge=0)
    why: Why


class Sleep(Contract):
    """The loop's last act before it stops. A `wake_at` of None means only when the owner acts."""

    slept_at: UtcDatetime
    wake_at: UtcDatetime | None
    cutover_at: UtcDatetime
    parked: tuple[Parked, ...] = Field(max_length=PARKED_LIMIT)
    release: str = Field(pattern=RELEASE_PATTERN)
    limit_usd: Usd
    status: int
    host_update: HostUpdate

    @model_validator(mode="after")
    def _each_run_once(self) -> Self:
        if len({parked.run_id for parked in self.parked}) != len(self.parked):
            raise ValueError("a run is parked once")
        return self


class Beat(Contract):
    """The loop is alive at `at`, on `host`, in `step` when it is in one."""

    at: UtcDatetime
    host: str = Field(pattern=HOST_PATTERN)
    step: str | None = Field(default=None, pattern=STEP_PATTERN)
    stopped: Stopped | None = None


class Alert(Contract):
    """What the starter last alerted about; `key` names the condition so it is sent once."""

    kind: AlertKind
    at: UtcDatetime
    key: str = Field(pattern=KEY_PATTERN)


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
    run_version: int,
    newest_owner_act: datetime | None,
    now: datetime,
    cap: timedelta,
) -> bool:
    """Whether the starter treats `parked` as nothing to do.

    It stays parked while the run is at the recorded version, no owner act for it is newer
    than the sleep, `now` is before `wake_at` when there is one, and `now` is before the
    sleep plus `cap`.
    """
    return (
        run_version == parked.version
        and (newest_owner_act is None or newest_owner_act <= sleep.slept_at)
        and (sleep.wake_at is None or now < sleep.wake_at)
        and now < sleep.slept_at + cap
    )

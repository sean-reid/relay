"""Facts for `decide` tests: a record, a sleep, store views, and instances in each state."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from relay_domain.choice import RunView
from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    LifecycleRecord,
    Parked,
    Sleep,
    Why,
)
from relay_domain.states import RunState
from relay_domain.work import NOT_HELD, Month
from relay_lifecycle.decide import (
    RUNNING_FOR,
    Instance,
    State,
)
from relay_store.work_view import StoredView, StoreViews

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SLEPT = NOW - timedelta(minutes=30)
WAKE = NOW + timedelta(minutes=30)
RUN = "1" * 64
OTHER = "2" * 64
LIMIT = Decimal("40.00")


def stored(run_id: str = RUN, version: int = 3, view: RunView | None = None) -> StoredView:
    return StoredView(run_id, version, view or RunView(RunState.RUNNING))


def views(*runs: StoredView, month: Month = NOT_HELD, **rest: object) -> StoreViews:
    return StoreViews(tuple(runs), month, **rest)  # type: ignore[arg-type]


def sleep(
    parked: tuple[Parked, ...] = (),
    wake_at: datetime | None = WAKE,
    slept_at: datetime = SLEPT,
    limit: str = "40.00",
    host_update: HostUpdate = HostUpdate.OK,
    dropped: int = 0,
) -> Sleep:
    return Sleep(
        slept_at=slept_at,
        wake_at=wake_at,
        cutover_at=slept_at - timedelta(hours=1),
        parked=parked,
        release="v1.0.0",
        limit_usd=limit,
        status=0,
        host_update=host_update,
        dropped_notices=dropped,
    )


def parked(run_id: str = RUN, version: int | None = 3, why: Why = Why.BACKOFF) -> Parked:
    return Parked(run_id=run_id, version=version, why=why)


def record(
    sleep_part: Sleep | None = None,
    beat_at: datetime | None = None,
    alert: Alert | None = None,
) -> LifecycleRecord:
    beat = None
    if beat_at is not None:
        beat = Beat(at=beat_at, host="relay", started_at=beat_at, cycle=1)
    return LifecycleRecord(
        schema_version="1.0",
        version=0,
        sleep=sleep_part,
        beat=beat,
        alert=alert,
        written_at=SLEPT,
    )


def alert(kind: AlertKind, key: str) -> Alert:
    return Alert(kind=kind, at=SLEPT, key=key)


STOPPED = Instance(State.STOPPED, NOW - timedelta(days=1))


def run_of(state: State, minutes_up: float = 60) -> Instance:
    return Instance(state, NOW - timedelta(minutes=minutes_up))


RUNNING_LONG = RUNNING_FOR + timedelta(minutes=1)
SILENT = Instance(State.RUNNING, NOW - RUNNING_LONG)
KEY = f"no_heartbeat:{SILENT.launched_at:%Y%m%dT%H%M%SZ}"

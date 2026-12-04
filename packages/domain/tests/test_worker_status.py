from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from relay_domain.control import StoreControl
from relay_domain.events import Actor, ActorKind
from relay_domain.held import MONTH_ACTOR
from relay_domain.lifecycle import (
    Beat,
    HostUpdate,
    LifecycleRecord,
    Parked,
    Sleep,
    Stopped,
    Why,
)
from relay_domain.worker_status import SleepReason, WorkerState, WorkerStatus, worker_status

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


def record(
    beat: Beat | None = None, sleep: Sleep | None = None, written: datetime = NOW
) -> LifecycleRecord:
    return LifecycleRecord(
        schema_version="1.0", version=1, beat=beat, sleep=sleep, written_at=written
    )


def beat(seconds: float, stopped: Stopped | None = None) -> Beat:
    return Beat(
        at=ago(seconds), host="m", started_at=ago(3600), cycle=1, step=None, stopped=stopped
    )


def sleep(seconds: float, wake: datetime | None = None) -> Sleep:
    return Sleep(
        slept_at=ago(seconds),
        wake_at=wake,
        cutover_at=ago(86400),
        parked=(),
        release="v1.0.0",
        limit_usd="40.00",
        status=0,
        host_update=HostUpdate.OK,
    )


def held(by: Actor, at: datetime) -> StoreControl:
    return StoreControl(
        schema_version="1.0",
        paused=True,
        changed_by=by,
        changed_at=at,
        spans=((at, None),),
        version=1,
    )


def test_a_state_takes_only_its_own_facts() -> None:
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.NONE, reason=SleepReason.IDLE)
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.SILENT)
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.ASLEEP, since="2026-12-01T00:00:00Z")
    assert WorkerStatus(state=WorkerState.NONE).alert is None


@pytest.mark.parametrize(("seconds", "state"), [(179, "working"), (180, "silent"), (181, "silent")])
def test_a_beat_is_live_only_while_newer_than_three_minutes(seconds: int, state: str) -> None:
    assert worker_status(record(beat(seconds)), None, NOW).state.value == state


@pytest.mark.parametrize(("seconds", "state"), [(179, "asleep"), (180, "silent"), (181, "silent")])
def test_a_beat_stopped_for_idle_with_no_sleep_is_asleep_until_three_minutes_old(
    seconds: int, state: str
) -> None:
    found = worker_status(record(beat(seconds, Stopped.IDLE)), None, NOW)
    assert found.state.value == state
    if state == "asleep":
        assert (found.since, found.reason) == (ago(seconds), SleepReason.IDLE)


def test_a_beat_stopped_on_request_is_silent_at_once() -> None:
    assert worker_status(record(beat(5, Stopped.REQUEST)), None, NOW).state is WorkerState.SILENT


def test_a_live_beat_newer_than_the_sleep_wins_and_an_older_one_does_not() -> None:
    assert worker_status(record(beat(10), sleep(60)), None, NOW).state is WorkerState.WORKING
    assert worker_status(record(beat(60), sleep(10)), None, NOW).state is WorkerState.ASLEEP
    stopped = record(beat(10, Stopped.IDLE), sleep(60))
    assert worker_status(stopped, None, NOW).state is WorkerState.ASLEEP


def test_a_month_hold_is_a_hold_through_its_month_and_not_after() -> None:
    parked = record(sleep=sleep(60))
    inside = held(MONTH_ACTOR, datetime(2026, 12, 2, tzinfo=UTC))
    assert worker_status(parked, inside, NOW).reason is SleepReason.MONTH
    past = held(MONTH_ACTOR, datetime(2026, 11, 20, tzinfo=UTC))
    assert worker_status(parked, past, NOW).reason is not SleepReason.MONTH
    owner = held(Actor(kind=ActorKind.OWNER, id="o"), datetime(2026, 12, 2, tzinfo=UTC))
    assert worker_status(parked, owner, NOW).reason is SleepReason.OWNER


@pytest.mark.parametrize(
    ("whys", "reason"),
    [
        ((Why.DAMAGED,), SleepReason.DAMAGED),
        ((Why.DAMAGED, Why.DAMAGED), SleepReason.DAMAGED),
        ((Why.DAMAGED, Why.HOLD), SleepReason.OWNER),
        ((Why.HOLD,), SleepReason.OWNER),
    ],
)
def test_a_sleep_that_left_only_damaged_runs_parked_has_its_own_reason(
    whys: tuple[Why, ...], reason: SleepReason
) -> None:
    entries = tuple(
        Parked(run_id=f"{index:032x}", version=1, why=why) for index, why in enumerate(whys)
    )
    asleep = sleep(60).model_copy(update={"parked": entries})
    running = held(Actor(kind=ActorKind.OWNER, id="o"), ago(3600)).model_copy(
        update={"paused": False, "spans": ((ago(3600), ago(1800)),)}
    )
    assert worker_status(record(sleep=asleep), running, NOW).reason is reason

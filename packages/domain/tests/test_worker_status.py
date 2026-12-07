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
from relay_domain.start_request import START_KEPT, START_LATE, StartRequest
from relay_domain.worker_status import (
    POWER_OFF_BEATS,
    SleepReason,
    WorkerState,
    WorkerStatus,
    worker_status,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


def record(
    beat: Beat | None = None, sleep: Sleep | None = None, written: datetime = NOW
) -> LifecycleRecord:
    return LifecycleRecord(
        schema_version="1.0", version=1, beat=beat, sleep=sleep, written_at=written
    )


def beat(seconds: float, stopped: Stopped | None = None, started: float = 3600) -> Beat:
    return Beat(
        at=ago(seconds), host="m", started_at=ago(started), cycle=1, step=None, stopped=stopped
    )


def requested(seconds: float) -> StartRequest:
    return StartRequest(schema_version="1.0", requested_at=ago(seconds))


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


def test_a_beat_beside_a_sleep_is_running_only_for_a_loop_that_started_after_the_sleep() -> None:
    late = record(beat(10), sleep(60))
    assert worker_status(late, None, NOW).state is WorkerState.ASLEEP
    woke = record(beat(10, started=30), sleep(60))
    assert worker_status(woke, None, NOW).state is WorkerState.WORKING
    assert worker_status(record(beat(60), sleep(10)), None, NOW).state is WorkerState.ASLEEP
    stopped = record(beat(10, Stopped.IDLE, started=30), sleep(60))
    assert worker_status(stopped, None, NOW).state is WorkerState.ASLEEP


def test_a_start_with_nothing_newer_is_starting_since_the_request() -> None:
    slept = record(beat(1800, Stopped.IDLE), sleep(1700))
    found = worker_status(slept, None, NOW, requested(60))
    assert (found.state, found.since, found.late) == (WorkerState.STARTING, ago(60), False)
    assert worker_status(None, None, NOW, requested(60)).state is WorkerState.STARTING
    cleared = worker_status(record(), None, NOW, requested(60))
    assert cleared.state is WorkerState.STARTING


def test_a_start_is_late_once_the_function_would_count_it_failed() -> None:
    limit = START_LATE.total_seconds()
    assert worker_status(None, None, NOW, requested(limit)).late is False
    assert worker_status(None, None, NOW, requested(limit + 1)).late is True


def test_a_beat_or_sleep_newer_than_the_start_ends_it() -> None:
    first = record(beat(30, started=40), sleep(300))
    assert worker_status(first, None, NOW, requested(60)).state is WorkerState.WORKING
    again = record(beat(100, Stopped.IDLE), sleep(30))
    assert worker_status(again, None, NOW, requested(60)).state is WorkerState.ASLEEP
    poweroff = record(beat(10, started=3000), sleep(100))
    assert worker_status(poweroff, None, NOW, requested(60)).state is WorkerState.ASLEEP


def test_only_a_starting_worker_has_a_late_flag() -> None:
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.STARTING, since=ago(5))
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.NONE, late=False)
    assert "late" not in WorkerStatus(state=WorkerState.NONE).model_dump(mode="json")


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


def test_a_beat_is_the_loops_own_only_after_it_started_after_the_sleep() -> None:
    at_sleep = record(beat(10, started=60), sleep(60))
    assert worker_status(at_sleep, None, NOW).state is WorkerState.ASLEEP
    after = record(beat(10, started=59), sleep(60))
    assert worker_status(after, None, NOW).state is WorkerState.WORKING


def test_a_beat_ten_minutes_after_the_sleep_is_the_loops_own_and_one_before_that_is_not() -> None:
    limit = POWER_OFF_BEATS.total_seconds()
    inside = record(beat(10), sleep(10 + limit))
    assert worker_status(inside, None, NOW).state is WorkerState.ASLEEP
    past = record(beat(10), sleep(10 + limit + 1))
    assert worker_status(past, None, NOW).state is WorkerState.WORKING
    stopped = record(beat(10, Stopped.IDLE), sleep(10 + limit + 1))
    assert worker_status(stopped, None, NOW).state is WorkerState.ASLEEP


def test_a_start_is_shown_for_two_hours_and_ignored_after() -> None:
    kept = START_KEPT.total_seconds()
    old = record(beat(kept + 600, Stopped.IDLE), sleep(kept + 500))
    assert worker_status(old, None, NOW, requested(kept - 1)).state is WorkerState.STARTING
    found = worker_status(old, None, NOW, requested(kept))
    assert found.state is WorkerState.ASLEEP


def test_an_old_start_with_no_record_reads_as_it_did_without_one() -> None:
    kept = START_KEPT.total_seconds()
    assert worker_status(None, None, NOW, requested(kept)).state is WorkerState.NONE
    assert worker_status(record(), None, NOW, requested(kept)).state is WorkerState.NONE
    assert worker_status(None, None, NOW, requested(kept - 1)).state is WorkerState.STARTING


def test_a_start_dated_with_a_beat_or_a_sleep_is_not_newer_than_it() -> None:
    same_beat = record(beat(30, Stopped.IDLE, started=40))
    assert worker_status(same_beat, None, NOW, requested(30)).state is not WorkerState.STARTING
    assert worker_status(same_beat, None, NOW, requested(29)).state is WorkerState.STARTING
    same_sleep = record(sleep=sleep(30))
    assert worker_status(same_sleep, None, NOW, requested(30)).state is WorkerState.ASLEEP
    assert worker_status(same_sleep, None, NOW, requested(29)).state is WorkerState.STARTING

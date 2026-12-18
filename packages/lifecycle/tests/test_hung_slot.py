"""`hung_slots` and `plan_slot` over records alone: which beat counts, and what each stage does."""

from datetime import UTC, datetime, timedelta

from decide_fixture import record

from relay_domain.lifecycle import Beat, HostUpdate, LifecycleRecord, Sleep, Stopped
from relay_domain.recoveries import Action, Recoveries, Recovery
from relay_domain.running_slots import RunningSlot, RunningSlots
from relay_lifecycle.decide import State
from relay_lifecycle.hung import (
    SLOT_ESCALATE_AFTER,
    SLOT_GRACE,
    hung_slots,
    plan_slot,
    slot_key,
)

LAUNCHED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
NOW = LAUNCHED + timedelta(hours=8)
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def slot(started: datetime, run: str = "run-aaaa", limit: float = 3600.0) -> RunningSlot:
    return RunningSlot(run_id=run, step="carry", started_at=started, limit_seconds=limit)


def beaten(at: datetime, stopped: Stopped | None = None) -> LifecycleRecord:
    made = Beat(at=at, host="relay", started_at=at, cycle=1, stopped=stopped)
    return record(beat_at=at).model_copy(update={"beat": made})


def listed(at: datetime, *slots: RunningSlot) -> RunningSlots:
    return RunningSlots(schema_version="1.0", at=at, host="relay", slots=slots)


def history(*steps: tuple[Action, datetime]) -> Recoveries:
    entries = tuple(Recovery(launched_at=LAUNCHED, at=at, action=a) for a, at in steps)
    return Recoveries(schema_version="1.0", version=0, entries=entries)


def test_only_a_slot_past_its_limit_and_grace_is_hung() -> None:
    inside = slot(NOW - HOUR - SLOT_GRACE + MIN)
    over = slot(NOW - HOUR - SLOT_GRACE - MIN, "run-bbbb")
    assert hung_slots(LAUNCHED, beaten(NOW - MIN), listed(NOW - MIN, inside), NOW) == ()
    assert hung_slots(LAUNCHED, beaten(NOW - MIN), listed(NOW - MIN, inside, over), NOW) == (over,)
    assert hung_slots(LAUNCHED, beaten(NOW - MIN), listed(NOW - MIN), NOW) == ()
    assert hung_slots(LAUNCHED, beaten(NOW - MIN), None, NOW) == ()
    assert hung_slots(LAUNCHED, None, listed(NOW - MIN, over), NOW) == ()


def test_the_slot_over_the_longest_comes_first() -> None:
    older = slot(NOW - 5 * HOUR, "run-bbbb")
    newer = slot(NOW - 3 * HOUR)
    found = hung_slots(LAUNCHED, beaten(NOW - MIN), listed(NOW - MIN, newer, older), NOW)
    assert found == (older, newer)


def test_a_list_or_beat_that_says_nothing_about_a_slot_is_not_read_for_one() -> None:
    over = slot(NOW - 5 * HOUR)
    fresh = beaten(NOW - MIN)
    assert hung_slots(LAUNCHED, fresh, listed(NOW - 25 * MIN, over), NOW) == ()
    assert hung_slots(LAUNCHED, beaten(NOW - 25 * MIN), listed(NOW - MIN, over), NOW) == ()
    stopped = beaten(NOW - MIN, Stopped.IDLE)
    assert hung_slots(LAUNCHED, stopped, listed(NOW - MIN, over), NOW) == ()
    assert (
        hung_slots(NOW - 30 * MIN, beaten(NOW - 40 * MIN), listed(NOW - 40 * MIN, over), NOW) == ()
    )
    assert hung_slots(NOW - 10 * MIN, fresh, listed(NOW - 20 * MIN, over), NOW) == ()


def test_a_sleep_recorded_at_or_after_the_list_ends_the_claim() -> None:
    over = slot(NOW - 5 * HOUR)
    made = Sleep(
        slept_at=NOW - 2 * MIN,
        wake_at=None,
        cutover_at=NOW - 3 * HOUR,
        parked=(),
        release="v1.0.0",
        limit_usd="40.00",
        status=10,
        host_update=HostUpdate.OK,
    )
    for slept in (NOW - 2 * MIN, NOW - MIN):
        with_sleep = beaten(NOW - MIN).model_copy(
            update={"sleep": made.model_copy(update={"slept_at": slept})}
        )
        assert hung_slots(LAUNCHED, with_sleep, listed(NOW - 2 * MIN, over), NOW) == ()
    before = beaten(NOW - MIN).model_copy(
        update={"sleep": made.model_copy(update={"slept_at": NOW - 3 * MIN})}
    )
    assert hung_slots(LAUNCHED, before, listed(NOW - 2 * MIN, over), NOW) == (over,)


def test_the_alert_key_names_the_set_of_runs_so_a_later_hang_is_told() -> None:
    one, two = slot(NOW - 5 * HOUR), slot(NOW - 4 * HOUR, "run-bbbb")
    assert slot_key(LAUNCHED, (one,)) == slot_key(LAUNCHED, (one,))
    assert slot_key(LAUNCHED, (one, two)) == slot_key(LAUNCHED, (two, one))
    assert slot_key(LAUNCHED, (one,)) != slot_key(LAUNCHED, (one, two))
    assert len(slot_key(LAUNCHED, (one, two))) <= 96


def test_a_slot_just_over_is_told_and_one_over_a_further_hour_is_stopped() -> None:
    just = slot(NOW - HOUR - SLOT_GRACE - MIN)
    told = plan_slot(State.RUNNING, LAUNCHED, (just,), None, NOW)
    assert (told.stop, told.record) == (False, None)
    assert told.notice is not None
    assert told.notice.key == slot_key(LAUNCHED, (just,))
    stuck = slot(NOW - HOUR - SLOT_GRACE - SLOT_ESCALATE_AFTER - MIN)
    stopped = plan_slot(State.RUNNING, LAUNCHED, (stuck,), None, NOW)
    assert (stopped.stop, stopped.force, stopped.record) == (True, False, Action.STOP)
    assert stopped.notice is not None
    assert stopped.notice.key.endswith(":stopped")


def test_a_machine_that_is_not_running_is_not_stopped_for_a_slot() -> None:
    stuck = slot(NOW - 5 * HOUR)
    assert plan_slot(State.STOPPING, LAUNCHED, (stuck,), None, NOW).stop is False


def test_two_stops_in_a_day_leave_a_third_to_the_owner() -> None:
    stuck = slot(NOW - 5 * HOUR)
    earlier = history((Action.STOP, NOW - 9 * HOUR), (Action.STOP, NOW - 8 * HOUR))
    earlier = Recoveries(
        schema_version="1.0",
        version=0,
        entries=tuple(
            e.model_copy(update={"launched_at": LAUNCHED - HOUR}) for e in earlier.entries
        ),
    )
    gave_up = plan_slot(State.RUNNING, LAUNCHED, (stuck,), earlier, NOW)
    assert (gave_up.stop, gave_up.record) == (False, Action.GAVE_UP)
    assert gave_up.notice is not None
    assert gave_up.notice.key.endswith(":gaveup")


def test_a_stop_that_does_not_take_is_forced_after_fifteen_minutes_then_failed() -> None:
    stuck = slot(NOW - 5 * HOUR)
    waiting = history((Action.STOP, NOW - 5 * MIN))
    assert plan_slot(State.RUNNING, LAUNCHED, (stuck,), waiting, NOW).stop is False
    forced = plan_slot(
        State.RUNNING, LAUNCHED, (stuck,), history((Action.STOP, NOW - 16 * MIN)), NOW
    )
    assert (forced.stop, forced.force, forced.record) == (True, True, Action.FORCE)
    failed = plan_slot(
        State.RUNNING,
        LAUNCHED,
        (stuck,),
        history((Action.STOP, NOW - 40 * MIN), (Action.FORCE, NOW - 16 * MIN)),
        NOW,
    )
    assert failed.record is Action.FAILED

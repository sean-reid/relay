"""`hung_slot` and `plan_slot` over records alone: which beat counts, and what each stage does."""

from datetime import UTC, datetime, timedelta

from decide_fixture import record

from relay_domain.lifecycle import Beat, LifecycleRecord, RunningSlot, Stopped
from relay_domain.recoveries import Action, Recoveries, Recovery
from relay_lifecycle.decide import State
from relay_lifecycle.hung import (
    SLOT_ESCALATE_AFTER,
    SLOT_GRACE,
    hung_slot,
    plan_slot,
)

LAUNCHED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
NOW = LAUNCHED + timedelta(hours=8)
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def slot(started: datetime, run: str = "run-aaaa", limit: float = 3600.0) -> RunningSlot:
    return RunningSlot(run_id=run, step="carry", started_at=started, limit_seconds=limit)


def beaten(at: datetime, *slots: RunningSlot, stopped: Stopped | None = None) -> LifecycleRecord:
    made = Beat(at=at, host="relay", started_at=at, cycle=1, stopped=stopped, slots=slots)
    return record(beat_at=at).model_copy(update={"beat": made})


def history(*steps: tuple[Action, datetime]) -> Recoveries:
    entries = tuple(Recovery(launched_at=LAUNCHED, at=at, action=a) for a, at in steps)
    return Recoveries(schema_version="1.0", version=0, entries=entries)


def test_only_a_slot_past_its_limit_and_grace_is_hung() -> None:
    inside = slot(NOW - HOUR - SLOT_GRACE + MIN)
    over = slot(NOW - HOUR - SLOT_GRACE - MIN, "run-bbbb")
    assert hung_slot(LAUNCHED, beaten(NOW - MIN, inside), NOW) is None
    assert hung_slot(LAUNCHED, beaten(NOW - MIN, inside, over), NOW) == over
    assert hung_slot(LAUNCHED, beaten(NOW - MIN), NOW) is None
    assert hung_slot(LAUNCHED, None, NOW) is None


def test_the_slot_over_the_longest_is_the_one_named() -> None:
    older = slot(NOW - 5 * HOUR, "run-bbbb")
    newer = slot(NOW - 3 * HOUR)
    assert hung_slot(LAUNCHED, beaten(NOW - MIN, newer, older), NOW) == older


def test_a_beat_that_says_nothing_about_a_slot_is_not_read_for_one() -> None:
    over = slot(NOW - 5 * HOUR)
    assert hung_slot(LAUNCHED, beaten(NOW - 25 * MIN, over), NOW) is None
    assert hung_slot(LAUNCHED, beaten(NOW - MIN, over, stopped=Stopped.IDLE), NOW) is None
    assert hung_slot(NOW - 30 * MIN, beaten(NOW - 40 * MIN, over), NOW) is None


def test_a_slot_just_over_is_told_and_one_over_a_further_hour_is_stopped() -> None:
    just = slot(NOW - HOUR - SLOT_GRACE - MIN)
    told = plan_slot(State.RUNNING, LAUNCHED, just, None, NOW)
    assert (told.stop, told.record) == (False, None)
    assert told.notice is not None
    assert told.notice.key.endswith(":slot")
    stuck = slot(NOW - HOUR - SLOT_GRACE - SLOT_ESCALATE_AFTER - MIN)
    stopped = plan_slot(State.RUNNING, LAUNCHED, stuck, None, NOW)
    assert (stopped.stop, stopped.force, stopped.record) == (True, False, Action.STOP)
    assert stopped.notice is not None
    assert stopped.notice.key.endswith(":stopped")


def test_a_machine_that_is_not_running_is_not_stopped_for_a_slot() -> None:
    stuck = slot(NOW - 5 * HOUR)
    assert plan_slot(State.STOPPING, LAUNCHED, stuck, None, NOW).stop is False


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
    gave_up = plan_slot(State.RUNNING, LAUNCHED, stuck, earlier, NOW)
    assert (gave_up.stop, gave_up.record) == (False, Action.GAVE_UP)
    assert gave_up.notice is not None
    assert gave_up.notice.key.endswith(":gaveup")


def test_a_stop_taken_for_this_boot_is_followed_by_the_usual_force_and_failure() -> None:
    stuck = slot(NOW - 5 * HOUR)
    waiting = history((Action.STOP, NOW - 5 * MIN))
    assert plan_slot(State.RUNNING, LAUNCHED, stuck, waiting, NOW).stop is False
    forced = plan_slot(State.RUNNING, LAUNCHED, stuck, history((Action.STOP, NOW - 16 * MIN)), NOW)
    assert (forced.stop, forced.force, forced.record) == (True, True, Action.FORCE)
    failed = plan_slot(
        State.RUNNING,
        LAUNCHED,
        stuck,
        history((Action.STOP, NOW - 40 * MIN), (Action.FORCE, NOW - 16 * MIN)),
        NOW,
    )
    assert failed.record is Action.FAILED

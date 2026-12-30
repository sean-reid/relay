"""`hung_slots` and `plan_slot` over records alone: which beat counts, and what each stage does."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from decide_fixture import record

from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    LifecycleRecord,
    Sleep,
    Stopped,
)
from relay_domain.notice import read
from relay_domain.pushover import MAX_BODY, check_limits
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


def slot(
    started: datetime, run: str = "run-aaaa", limit: float = 3600.0, task: str | None = None
) -> RunningSlot:
    return RunningSlot(
        run_id=run, task_id=task, step="carry", started_at=started, limit_seconds=limit
    )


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
    assert len(slot_key(LAUNCHED, tuple(slot(NOW, run=f"run-{n:04d}") for n in range(30)))) <= 96


def alert_for(key: str) -> Alert:
    return Alert(kind=AlertKind.NO_HEARTBEAT, at=NOW, key=key)


def test_a_set_that_gains_a_run_is_told_and_one_that_shrinks_or_repeats_is_not() -> None:
    one = slot(NOW - 2 * HOUR)
    two = slot(NOW - 100 * MIN, run="run-bbbb")
    three = slot(NOW - 90 * MIN, run="run-cccc")
    held = alert_for(slot_key(LAUNCHED, (one, two)))
    same = plan_slot(State.RUNNING, LAUNCHED, (one, two), None, held, NOW)
    assert same.notice is None
    shrunk = plan_slot(State.RUNNING, LAUNCHED, (one,), None, held, NOW)
    assert shrunk.notice is None
    grown = plan_slot(State.RUNNING, LAUNCHED, (one, two, three), None, held, NOW)
    assert grown.notice is not None
    assert grown.notice.key == slot_key(LAUNCHED, (one, two, three))
    other_boot = alert_for(slot_key(LAUNCHED - HOUR, (one, two)))
    assert plan_slot(State.RUNNING, LAUNCHED, (one,), None, other_boot, NOW).notice is not None


def test_a_slot_just_over_is_told_and_one_over_a_further_hour_is_stopped() -> None:
    just = slot(NOW - HOUR - SLOT_GRACE - MIN)
    told = plan_slot(State.RUNNING, LAUNCHED, (just,), None, None, NOW)
    assert (told.stop, told.record) == (False, None)
    assert told.notice is not None
    assert told.notice.key == slot_key(LAUNCHED, (just,))
    stuck = slot(NOW - HOUR - SLOT_GRACE - SLOT_ESCALATE_AFTER - MIN)
    stopped = plan_slot(State.RUNNING, LAUNCHED, (stuck,), None, None, NOW)
    assert (stopped.stop, stopped.force, stopped.record) == (True, False, Action.STOP)
    assert stopped.notice is not None
    assert stopped.notice.key.endswith(":stopped")


def test_a_machine_that_is_not_running_is_not_stopped_for_a_slot() -> None:
    stuck = slot(NOW - 5 * HOUR)
    assert plan_slot(State.STOPPING, LAUNCHED, (stuck,), None, None, NOW).stop is False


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
    gave_up = plan_slot(State.RUNNING, LAUNCHED, (stuck,), earlier, None, NOW)
    assert (gave_up.stop, gave_up.record) == (False, Action.GAVE_UP)
    assert gave_up.notice is not None
    assert gave_up.notice.key.endswith(":gaveup")


def test_a_stop_that_does_not_take_is_forced_after_fifteen_minutes_then_failed() -> None:
    stuck = slot(NOW - 5 * HOUR)
    waiting = history((Action.STOP, NOW - 5 * MIN))
    assert plan_slot(State.RUNNING, LAUNCHED, (stuck,), waiting, None, NOW).stop is False
    forced = plan_slot(
        State.RUNNING, LAUNCHED, (stuck,), history((Action.STOP, NOW - 16 * MIN)), None, NOW
    )
    assert (forced.stop, forced.force, forced.record) == (True, True, Action.FORCE)
    failed = plan_slot(
        State.RUNNING,
        LAUNCHED,
        (stuck,),
        history((Action.STOP, NOW - 40 * MIN), (Action.FORCE, NOW - 16 * MIN)),
        None,
        NOW,
    )
    assert failed.record is Action.FAILED


def test_two_steps_of_one_run_are_judged_each_and_named_by_task() -> None:
    first = slot(NOW - 5 * HOUR, task="parse")
    second = slot(NOW - 3 * HOUR, task="lint")
    inside = slot(NOW - 5 * MIN, task="docs")
    found = hung_slots(LAUNCHED, beaten(NOW - MIN), listed(NOW - MIN, second, inside, first), NOW)
    assert found == (first, second)
    assert slot_key(LAUNCHED, (first,)) != slot_key(LAUNCHED, (second,))
    assert slot_key(LAUNCHED, (first,)) != slot_key(LAUNCHED, (slot(NOW),))


@pytest.mark.parametrize("count", [1, 3, 5, 10, 50])
def test_the_stuck_notice_fits_the_phone_and_keeps_when_the_machine_stops(count: int) -> None:
    slots = tuple(
        RunningSlot(
            run_id=f"run-{n:060d}",
            task_id=f"task-{n:058d}",
            step="s" * 32,
            started_at=NOW - SLOT_GRACE - MIN,
            limit_seconds=0.000012345678,
        )
        for n in range(count)
    )
    raised = plan_slot(State.RUNNING, LAUNCHED, slots, None, None, NOW).notice
    assert raised is not None
    delivered = read(None, raised.text, {})
    check_limits(delivered)
    assert delivered.body == raised.text
    assert len(raised.text) <= MAX_BODY

    by = slots[0].overdue_since(SLOT_GRACE) + SLOT_ESCALATE_AFTER
    assert raised.text.endswith(
        f"If the first is still stuck at {by:%Y-%m-%d %H:%M} UTC, relay stops the machine."
    )
    named = [s for s in slots if f"Run {s.run_id} task {s.task_id} " in raised.text]
    assert named == list(slots[: len(named)])
    assert len(named) >= min(count, 3)
    rest = count - len(named)
    counted = re.findall(r"And (\d+) more (?:is|are) stuck\.", raised.text)
    assert counted == ([str(rest)] if rest else [])


def test_short_ids_leave_room_to_name_more_slots() -> None:
    slots = tuple(slot(NOW - 2 * HOUR, f"run-{n:04d}") for n in range(50))
    raised = plan_slot(State.RUNNING, LAUNCHED, slots, None, None, NOW).notice
    assert raised is not None
    named = sum(f"Run {s.run_id} " in raised.text for s in slots)
    assert named > 5
    assert f"And {50 - named} more are stuck." in raised.text

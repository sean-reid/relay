"""A whole tick over a loop that beats while a slot stays past its limit: the owner is told first,
the machine is stopped only if the slot stays over, and a healthy slot or a silent machine is
judged as before."""

from datetime import datetime, timedelta

from hung_fixture import LOST, MIN, add, asked, beat, boot, listed, running, stops

from relay_domain.recoveries import Action
from relay_domain.running_slots import RunningSlot
from relay_lifecycle.hung import slot_key
from rig_fixture import Rig

RUN = "0194f5a0-0000-7000-8000-000000000001"
SECOND = "0194f5a0-0000-7000-8000-000000000002"
HOUR = timedelta(hours=1)


def slot(
    started: datetime, limit: float = 3600.0, run: str = RUN, task: str | None = None
) -> RunningSlot:
    return RunningSlot(
        run_id=run, task_id=task, step="carry", started_at=started, limit_seconds=limit
    )


def test_a_slot_just_over_its_limit_tells_the_owner_once_and_stops_nothing(rig: Rig) -> None:
    now = rig.now
    launched = now - 5 * HOUR
    stuck = slot(now - 2 * HOUR)
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, stuck)
    found = running(rig, now, launched, message=True)
    assert (found["recovery"], found["notice"]) == (None, "raise no_heartbeat")
    assert asked(rig) == []
    text = rig.messages()[0]
    assert text.startswith("relay worker has a stuck run.")
    assert f"Run {RUN} has been in step carry since" in text
    assert "still answers, so relay left it" in text
    held = rig.alert()
    assert held is not None
    assert held.key == slot_key(launched, (stuck,))

    beat(rig, now + 4 * MIN, started_at=launched + 2 * MIN)
    listed(rig, now + 4 * MIN, stuck)
    again = running(rig, now + 5 * MIN, launched)
    assert (again["recovery"], again["notice"]) == (None, None)
    assert rig.messages() == []
    assert rig.alert() == held
    assert stops(rig) == []


def test_a_second_run_that_hangs_later_in_the_boot_is_told_too(rig: Rig) -> None:
    now = rig.now
    launched = now - 5 * HOUR
    first, second = slot(now - 2 * HOUR), slot(now - 80 * MIN, run=SECOND)
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, first)
    running(rig, now, launched, message=True)
    beat(rig, now + 4 * MIN, started_at=launched + 2 * MIN)
    listed(rig, now + 4 * MIN, first, second)
    found = running(rig, now + 5 * MIN, launched, message=True)
    assert found["notice"] == "raise no_heartbeat"
    assert f"Run {RUN}" in rig.messages()[0]
    assert f"Run {SECOND}" in rig.messages()[0]
    held = rig.alert()
    assert held is not None
    assert held.key == slot_key(launched, (first, second))


def test_a_slot_that_stays_over_a_further_hour_stops_the_machine_without_asking_systems_manager(
    rig: Rig,
) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, slot(now - 3 * HOUR))
    found = running(rig, now, launched, stop=False, message=True)
    assert (found["recovery"], found["notice"]) == ("stop", "raise no_heartbeat")
    assert asked(rig) == ["StopInstances"]
    assert stops(rig) == [False]
    text = rig.messages()[0]
    assert text.startswith("relay worker hung. Run ")
    assert "The machine still answers, but the run stayed stuck for another hour." in text
    held = rig.alert()
    assert held is not None
    assert held.key.endswith(":stopped")


def test_a_stop_that_does_not_take_is_forced_while_the_loop_still_beats(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    stuck = slot(now - 3 * HOUR)
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, stuck)
    running(rig, now, launched, stop=False, message=True)
    later = now + 16 * MIN
    beat(rig, later - MIN, started_at=launched + 2 * MIN)
    listed(rig, later - MIN, stuck)
    found = running(rig, later, launched, stop=True)
    assert found["recovery"] == "force"
    assert stops(rig) == [False, True]


def test_a_slot_inside_its_limit_and_grace_is_left_alone(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, slot(now - 70 * MIN), slot(now - 5 * MIN, run=SECOND))
    found = running(rig, now, launched)
    assert (found["recovery"], found["notice"]) == (None, None)
    assert asked(rig) == []
    assert rig.store.recoveries.read() is None


def test_a_slot_item_that_is_missing_or_stale_is_no_slot(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    boot(rig, launched, (now - MIN,))
    assert running(rig, now, launched)["recovery"] is None
    listed(rig, now - 30 * MIN, slot(now - 5 * HOUR))
    assert running(rig, now, launched)["recovery"] is None
    assert asked(rig) == []


def test_the_cap_on_stops_in_a_day_holds_for_a_hung_slot(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    first, second = now - 9 * HOUR, now - 8 * HOUR
    add(rig, first - HOUR, first)
    add(rig, second - HOUR, second)
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, slot(now - 3 * HOUR))
    found = running(rig, now, launched, message=True)
    assert (found["recovery"], found["notice"]) == ("gave_up", "raise no_heartbeat")
    assert stops(rig) == []
    assert "relay did not stop it" in rig.messages()[0]
    entries = rig.store.recoveries.read()
    assert entries is not None
    assert entries.entries[-1].action is Action.GAVE_UP


def test_a_silent_machine_with_a_slot_over_is_judged_by_its_silence_not_its_slot(
    rig: Rig,
) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    rig.submit()
    boot(rig, launched, (now - 30 * MIN,))
    listed(rig, now - 30 * MIN, slot(now - 3 * HOUR))
    found = running(rig, now, launched, ping=("Online", now - MIN), message=True)
    assert found["recovery"] is None
    assert stops(rig) == []
    assert "not beating" in rig.messages()[0]
    later = now + 15 * MIN
    lost = running(rig, later, launched, ping=(LOST, now + MIN), stop=False, message=True)
    assert lost["recovery"] == "stop"
    assert stops(rig) == [False]


def test_two_hung_steps_of_one_run_are_both_in_the_notice_and_a_later_one_is_told(
    rig: Rig,
) -> None:
    now = rig.now
    launched = now - 5 * HOUR
    first, second = slot(now - 2 * HOUR, task="parse"), slot(now - 100 * MIN, task="lint")
    boot(rig, launched, (now - MIN,))
    listed(rig, now - MIN, first, second)
    found = running(rig, now, launched, message=True)
    assert (found["recovery"], found["notice"]) == (None, "raise no_heartbeat")
    text = rig.messages()[0]
    assert f"Run {RUN} task parse has been in step carry since" in text
    assert f"Run {RUN} task lint has been in step carry since" in text
    assert stops(rig) == []

    third = slot(now - 80 * MIN, task="docs")
    beat(rig, now + 4 * MIN, started_at=launched + 2 * MIN)
    listed(rig, now + 4 * MIN, first, second, third)
    again = running(rig, now + 5 * MIN, launched, message=True)
    assert again["notice"] == "raise no_heartbeat"
    assert f"Run {RUN} task docs has been in step carry since" in rig.messages()[0]

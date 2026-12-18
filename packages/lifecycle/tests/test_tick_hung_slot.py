"""A whole tick over a loop that beats while a slot stays past its limit: the owner is told first,
the machine is stopped only if the slot stays over, and a healthy slot or a silent machine is
judged as before."""

from datetime import datetime, timedelta
from typing import Any

from hung_fixture import LOST, MIN, add, asked, boot, running, stops

from relay_domain.recoveries import Action
from rig_fixture import Rig

RUN = "0194f5a0-0000-7000-8000-000000000001"
HOUR = timedelta(hours=1)


def slot(started: datetime, limit: float = 3600.0, run: str = RUN) -> dict[str, Any]:
    return {"run_id": run, "step": "carry", "started_at": started, "limit_seconds": limit}


def test_a_slot_just_over_its_limit_tells_the_owner_once_and_stops_nothing(rig: Rig) -> None:
    now = rig.now
    launched = now - 5 * HOUR
    rig.submit()
    boot(rig, launched, (now - MIN,), slots=[slot(now - 2 * HOUR)])
    found = running(rig, now, launched, message=True)
    assert (found["recovery"], found["notice"]) == (None, "raise no_heartbeat")
    assert asked(rig) == []
    text = rig.messages()[0]
    assert text.startswith("relay worker has a stuck run.")
    assert f"Run {RUN} has been in step carry since" in text
    assert "still answers, so relay left it" in text
    held = rig.alert()
    assert held is not None
    assert held.key.endswith(":slot")

    boot(rig, launched, (now + 4 * MIN,), slots=[slot(now - 2 * HOUR)])
    again = running(rig, now + 5 * MIN, launched)
    assert (again["recovery"], again["notice"]) == (None, None)
    assert rig.messages() == []
    assert rig.alert() == held
    assert stops(rig) == []


def test_a_slot_that_stays_over_a_further_hour_stops_the_machine_without_asking_systems_manager(
    rig: Rig,
) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    boot(rig, launched, (now - MIN,), slots=[slot(now - 3 * HOUR)])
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
    boot(rig, launched, (now - MIN,), slots=[slot(now - 3 * HOUR)])
    running(rig, now, launched, stop=False)
    later = now + 16 * MIN
    boot(rig, launched, (later - MIN,), slots=[slot(now - 3 * HOUR)])
    found = running(rig, later, launched, stop=True)
    assert found["recovery"] == "force"
    assert stops(rig) == [False, True]


def test_a_slot_inside_its_limit_and_grace_is_left_alone(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    boot(
        rig,
        launched,
        (now - MIN,),
        slots=[slot(now - 70 * MIN), slot(now - 5 * MIN, run="run-bbbb")],
    )
    found = running(rig, now, launched)
    assert (found["recovery"], found["notice"]) == (None, None)
    assert asked(rig) == []
    assert rig.store.recoveries.read() is None


def test_the_cap_on_stops_in_a_day_holds_for_a_hung_slot(rig: Rig) -> None:
    now = rig.now
    launched = now - 6 * HOUR
    first, second = now - 9 * HOUR, now - 8 * HOUR
    add(rig, first - HOUR, first)
    add(rig, second - HOUR, second)
    boot(rig, launched, (now - MIN,), slots=[slot(now - 3 * HOUR)])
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
    boot(rig, launched, (now - 30 * MIN,), slots=[slot(now - 3 * HOUR)])
    found = running(rig, now, launched, ping=("Online", now - MIN), message=True)
    assert found["recovery"] is None
    assert stops(rig) == []
    assert "not beating" in rig.messages()[0]
    lost = running(rig, now + 5 * MIN, launched, ping=(LOST, now + MIN), stop=False)
    assert lost["recovery"] == "stop"

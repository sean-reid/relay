"""A whole tick over a hung machine: the incident's timeline, the machines that are only quiet, the
cap on stops, a stop that does not take, and a role that refuses."""

import logging
from datetime import datetime, timedelta

import pytest
from hung_fixture import LOST, MIN, add, asked, beat, boot, running, sleep_record, stops

from relay_domain.lifecycle import Alert, AlertKind, Stopped
from relay_domain.recoveries import Action
from relay_domain.work import MONTH_ACTOR
from relay_store.dynamo_items import n, s
from relay_store.dynamo_recoveries import DamagedRecoveriesError
from relay_store.errors import LifecycleRaceError
from rig_fixture import Rig


def test_the_incident_is_recovered_with_one_notice(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    rig.submit()
    boot(rig, launched, (hung - 2 * MIN, hung))
    lost = (LOST, hung + timedelta(seconds=30))

    found = running(rig, hung + 13 * MIN, launched, message=True)
    assert found["notice"] == "raise no_heartbeat"
    assert "not beating" in rig.messages()[0]
    assert asked(rig) == []

    assert running(rig, hung + 18 * MIN, launched)["recovery"] is None
    assert asked(rig) == []

    found = running(rig, hung + 23 * MIN, launched, ping=lost, stop=False, message=True)
    assert (found["recovery"], found["notice"]) == ("stop", "raise no_heartbeat")
    assert stops(rig) == [False]
    text = rig.messages()[0]
    assert text.startswith("relay worker hung. Its last beat was")
    assert f"{hung:%Y-%m-%d %H:%M} UTC, in step carry of cycle 7" in text
    assert f"stopped the machine at {hung + 23 * MIN:%Y-%m-%d %H:%M} UTC" in text
    held = rig.alert()
    assert held is not None
    assert held.kind is AlertKind.NO_HEARTBEAT
    assert held.key.endswith(":stopped")

    found = running(rig, hung + 28 * MIN, launched, state="stopping")
    assert (found["recovery"], found["notice"], asked(rig)) == (None, None, [])
    assert rig.alert() == held

    started = hung + 33 * MIN
    rig.parameters()
    rig.instance("stopped", launched)
    rig.start_accepted()
    found = rig.tick(started)
    assert (found["started"], found["reason"]) == (True, "work")
    assert rig.alert() is None

    restarted = started + MIN
    boot(rig, restarted, (restarted + 24 * MIN,))
    assert running(rig, restarted + 25 * MIN, restarted)["recovery"] is None
    assert rig.messages() == []
    entries = rig.store.recoveries.read()
    assert entries is not None
    assert [(e.action, e.launched_at) for e in entries.entries] == [(Action.STOP, launched)]


def test_a_stop_is_asked_once_per_boot(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    lost = (LOST, hung + MIN)
    running(rig, hung + 25 * MIN, launched, ping=lost, stop=False, message=True)
    for minutes in (30, 35, 38):
        found = running(rig, hung + minutes * MIN, launched)
        assert found["recovery"] is None
    assert stops(rig) == [False]
    assert len(rig.messages()) == 0


@pytest.mark.parametrize(
    "case",
    [
        "an update that has run for three hours, no loop yet",
        "a beat from an earlier boot, the update still running",
        "a start-up phase that beat a minute ago",
        "a start-up phase quiet for nineteen minutes",
        "a long step the host timer is beating",
        "the loop wrote its sleep and is powering off",
        "a sleep written after the last beat",
        "a sleep written this boot with no beat",
    ],
)
def test_a_machine_that_is_only_quiet_is_never_asked_about(rig: Rig, case: str) -> None:
    now = rig.now
    launched = now - timedelta(hours=3)
    if case.startswith("an update"):
        sleep_record(rig, launched - 30 * MIN)
    elif case.startswith("a beat from an earlier"):
        boot(rig, launched - timedelta(hours=9), (launched - timedelta(hours=8),))
    elif "beat a minute ago" in case:
        boot(rig, launched, (now - MIN,), step="starting")
    elif "nineteen" in case:
        boot(rig, launched, (now - 19 * MIN,), step="starting")
    elif "long step" in case:
        launched = now - timedelta(hours=10)
        boot(rig, launched, (now - MIN,), step="carry")
    elif "powering off" in case:
        boot(rig, launched, (now - 55 * MIN,), stopped=Stopped.IDLE)
        sleep_record(rig, now - 55 * MIN + MIN)
    elif "sleep written after" in case:
        boot(rig, launched, (now - timedelta(hours=1),))
        sleep_record(rig, now - timedelta(minutes=50))
    else:
        launched = now - timedelta(hours=6)
        boot(rig, launched, ())
        sleep_record(rig, now - 55 * MIN)
    found = running(rig, now, launched)
    assert found["recovery"] is None
    assert asked(rig) == []


def test_a_quiet_machine_that_systems_manager_still_hears_is_only_alerted(rig: Rig) -> None:
    now = rig.now
    launched = now - timedelta(hours=4)
    rig.submit()
    boot(rig, launched, (now - timedelta(hours=3),))
    found = running(rig, now, launched, ping=("Online", now - MIN), message=True)
    assert found["recovery"] is None
    assert found["notice"] == "raise no_heartbeat"
    assert stops(rig) == []
    assert rig.store.recoveries.read() is None


def test_a_boot_with_no_beat_past_the_update_bound_is_stopped_when_lost(rig: Rig) -> None:
    now = rig.now
    launched = now - timedelta(hours=5, minutes=5)
    sleep_record(rig, launched - 30 * MIN)
    found = running(
        rig, now, launched, ping=(LOST, now - timedelta(hours=4)), stop=False, message=True
    )
    assert found["recovery"] == "stop"
    assert "It started at" in rig.messages()[0]
    assert "has not beaten since" in rig.messages()[0]


def test_a_boot_with_no_beat_past_the_bound_is_left_when_systems_manager_hears_it(
    rig: Rig,
) -> None:
    now = rig.now
    launched = now - timedelta(hours=6)
    sleep_record(rig, launched - 30 * MIN)
    found = running(rig, now, launched, ping=("Online", now - MIN))
    assert found["recovery"] is None
    assert stops(rig) == []


def test_a_machine_systems_manager_does_not_list_is_not_stopped(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    rig.parameters()
    rig.instance("running", launched)
    rig.ping_unlisted()
    found = rig.tick(hung + 30 * MIN)
    assert found["recovery"] is None
    assert stops(rig) == []


def test_a_lost_machine_for_less_than_ten_minutes_waits(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    found = running(rig, hung + 30 * MIN, launched, ping=(LOST, hung + 25 * MIN))
    assert found["recovery"] is None
    assert stops(rig) == []


def test_a_third_hang_in_a_day_is_told_once_and_not_stopped(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    first, second = hung - timedelta(hours=9), hung - timedelta(hours=4)
    add(rig, first - timedelta(hours=1), first)
    add(rig, second - timedelta(hours=1), second)
    boot(rig, launched, (hung,))
    lost = (LOST, hung + MIN)
    found = running(rig, hung + 25 * MIN, launched, ping=lost, message=True)
    assert (found["recovery"], found["notice"]) == ("gave_up", "raise no_heartbeat")
    assert stops(rig) == []
    text = rig.messages()[0]
    assert text.startswith("relay worker hung again and relay did not stop it.")
    assert f"{first:%Y-%m-%d %H:%M} UTC and {second:%Y-%m-%d %H:%M} UTC" in text
    assert "stops at most 2 in a day" in text
    for minutes in (30, 35):
        assert running(rig, hung + minutes * MIN, launched)["recovery"] is None
    assert rig.messages() == []
    held = rig.alert()
    assert held is not None
    assert held.key.endswith(":gaveup")


def test_stops_older_than_a_day_do_not_count(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    for hours in (40, 30):
        old = hung - timedelta(hours=hours)
        add(rig, old - MIN, old)
    boot(rig, launched, (hung,))
    found = running(
        rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True
    )
    assert found["recovery"] == "stop"


def test_a_stop_the_machine_ignores_is_forced_once_then_given_up_on(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    lost = (LOST, hung + MIN)
    running(rig, hung + 25 * MIN, launched, ping=lost, stop=False, message=True)
    assert running(rig, hung + 35 * MIN, launched, state="stopping")["recovery"] is None
    found = running(rig, hung + 41 * MIN, launched, state="stopping", stop=True)
    assert (found["recovery"], found["notice"]) == ("force", None)
    assert running(rig, hung + 50 * MIN, launched, state="stopping")["recovery"] is None
    found = running(rig, hung + 57 * MIN, launched, state="stopping", message=True)
    assert (found["recovery"], found["notice"]) == ("failed", "raise no_heartbeat")
    assert "still up after relay stopped it and then forced it" in rig.messages()[0]
    assert running(rig, hung + 70 * MIN, launched, state="stopping")["recovery"] is None
    assert stops(rig) == [False, True]
    held = rig.alert()
    assert held is not None
    assert held.key.endswith(":failed")


def test_a_recovery_never_starts_a_machine_the_month_holds(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    rig.store.control.set_store(True, MONTH_ACTOR, hung + 26 * MIN)
    found = running(rig, hung + 31 * MIN, launched, state="stopped")
    assert (found["start"], found["reason"]) == (False, "no_work")
    assert "StartInstances" not in rig.operations
    assert rig.alert() is None


def test_a_recovery_replaces_a_held_alert_and_the_others_return(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    rig.store.lifecycle.alerted(Alert(kind=AlertKind.START_FAILED, at=hung, key="start_failed:x"))
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    held = rig.alert()
    assert held is not None
    assert held.kind is AlertKind.NO_HEARTBEAT


@pytest.mark.parametrize(
    ("refused", "code"),
    [("describe", "AccessDeniedException"), ("stop", "UnauthorizedOperation")],
)
def test_an_old_role_leaves_todays_alert_and_one_line_in_the_log(
    rig: Rig, caplog: pytest.LogCaptureFixture, refused: str, code: str
) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    rig.submit()
    boot(rig, launched, (hung,))
    found = running(rig, hung + 13 * MIN, launched, message=True)
    assert found["notice"] == "raise no_heartbeat"
    for minutes in (25, 30):
        rig.parameters()
        rig.instance("running", launched)
        if refused == "describe":
            rig.ping_refused(code)
        else:
            rig.ping(LOST, hung + MIN)
            rig.stop_refused(code)
        with caplog.at_level(logging.WARNING, logger="relay_lifecycle"):
            caplog.clear()
            found = rig.tick(hung + minutes * MIN)
        assert found["problems"] == []
        assert found["recovery"] is None
        assert found["notice"] is None
        lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(lines) == 1
        assert code in lines[0]
        assert "only alerted" in lines[0]
    assert rig.messages() == []
    assert rig.store.recoveries.read() is None
    held = rig.alert()
    assert held is not None
    assert held.key.startswith("no_heartbeat:")
    assert not held.key.endswith(":stopped")


def test_a_damaged_steps_record_stops_nothing_and_fails_the_tick(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    rig.store.records.client.put_item(  # type: ignore[attr-defined]
        TableName=rig.store.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": s("LIFECYCLE"), "sk": s("RECOVERY"), "record": s("{"), "version": n(0)},
    )
    rig.parameters()
    rig.instance("running", launched)
    with pytest.raises(DamagedRecoveriesError):
        rig.tick(hung + 25 * MIN)
    assert stops(rig) == []


def test_a_steps_record_that_changed_meanwhile_is_not_overwritten(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = rig.now
    add(rig, now - timedelta(hours=1), now - 30 * MIN)
    monkeypatch.setattr(rig.store.recoveries, "_load", lambda deadline: (None, None))
    with pytest.raises(LifecycleRaceError):
        add(rig, now - 20 * MIN, now)
    monkeypatch.undo()
    found = rig.store.recoveries.read()
    assert found is not None
    assert len(found.entries) == 1


def rested(rig: Rig, at: datetime, launched: datetime, how: str) -> None:
    boot(rig, launched, (at,), step=None, stopped=Stopped.IDLE)
    if how == "sleep":
        sleep_record(rig, at + MIN)


@pytest.mark.parametrize("how", ["sleep", "stopped beat"])
def test_a_machine_that_hangs_while_powering_off_is_stopped_past_the_bound(
    rig: Rig, how: str
) -> None:
    rested_at = rig.now
    launched = rested_at - timedelta(hours=2)
    rested(rig, rested_at, launched, how)
    last = rested_at + MIN if how == "sleep" else rested_at
    lost = (LOST, last + MIN)
    assert running(rig, last + 59 * MIN, launched)["recovery"] is None
    assert asked(rig) == []

    found = running(rig, last + 61 * MIN, launched, ping=lost, stop=False, message=True)
    assert (found["recovery"], found["notice"]) == ("stop", "raise no_heartbeat")
    assert stops(rig) == [False]
    text = rig.messages()[0]
    assert text.startswith("relay worker hung. The loop stopped at")
    assert f"{last:%Y-%m-%d %H:%M} UTC and the machine has not powered off" in text
    assert running(rig, last + 66 * MIN, launched, state="stopping")["recovery"] is None
    found = running(rig, last + 77 * MIN, launched, state="stopping", stop=True)
    assert found["recovery"] == "force"
    assert stops(rig) == [False, True]


def test_a_slow_power_off_that_systems_manager_still_hears_is_left_alone(rig: Rig) -> None:
    rested_at = rig.now
    launched = rested_at - timedelta(hours=2)
    rested(rig, rested_at, launched, "sleep")
    found = running(rig, rested_at + 3 * 60 * MIN, launched, ping=("Online", rested_at + 179 * MIN))
    assert found["recovery"] is None
    assert stops(rig) == []
    assert rig.store.recoveries.read() is None


def test_a_machine_whose_power_off_is_only_just_lost_waits(rig: Rig) -> None:
    rested_at = rig.now
    launched = rested_at - timedelta(hours=2)
    rested(rig, rested_at, launched, "sleep")
    now = rested_at + 90 * MIN
    found = running(rig, now, launched, ping=(LOST, now - 5 * MIN))
    assert found["recovery"] is None
    assert stops(rig) == []


def test_a_machine_the_owner_woke_again_is_not_a_hung_power_off(rig: Rig) -> None:
    slept = rig.now
    launched = slept + 30 * MIN
    sleep_record(rig, slept)
    found = running(rig, launched + 2 * 60 * MIN, launched)
    assert found["recovery"] is None
    assert asked(rig) == []


def test_a_machine_held_awake_after_the_loop_stopped_is_left_alone(rig: Rig) -> None:
    now = rig.now
    launched = now - timedelta(hours=5)
    boot(rig, launched, (now - 2 * 60 * MIN,), step=None, stopped=Stopped.IDLE)
    found = running(rig, now, launched, ping=("Online", now - MIN))
    assert found["recovery"] is None
    assert stops(rig) == []
    assert rig.store.recoveries.read() is None


def test_a_loop_that_started_again_after_its_sleep_is_not_a_hung_power_off(rig: Rig) -> None:
    now = rig.now
    launched = now - timedelta(hours=5)
    boot(rig, launched, ())
    sleep_record(rig, now - 2 * 60 * MIN)
    beat(rig, now - MIN)
    found = running(rig, now, launched)
    assert found["recovery"] is None
    assert asked(rig) == []
    found = running(
        rig, now + 30 * MIN, launched, ping=(LOST, now + 5 * MIN), stop=False, message=True
    )
    assert found["recovery"] == "stop"
    assert "Its last beat was" in rig.messages()[0]

"""`silence` and `unsent` over records alone: the bound for a machine that hangs while powering off,
and the stopped notice that is still owed."""

from datetime import UTC, datetime, timedelta

import pytest
from decide_fixture import record, sleep

from relay_domain.lifecycle import Beat, LifecycleRecord, Stopped
from relay_domain.recoveries import Action, Recoveries, Recovery
from relay_lifecycle.hung import (
    POWER_OFF_BOUND,
    RESEND_FOR,
    Silence,
    silence,
    stopped_again,
    unsent,
)

LAUNCHED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def beaten(at: datetime, stopped: Stopped | None = None) -> LifecycleRecord:
    found = record(beat_at=at)
    assert found.beat is not None
    made = Beat(at=at, host="relay", started_at=at, cycle=1, stopped=stopped)
    return found.model_copy(update={"beat": made})


def test_the_bound_is_longer_than_the_slowest_unit_stop_and_the_failsafe_power_off() -> None:
    worker_stop = timedelta(seconds=600)
    shutdown = timedelta(seconds=90)
    failsafe = timedelta(minutes=30 + 5 + 5) + shutdown
    assert worker_stop + shutdown < POWER_OFF_BOUND
    assert failsafe < POWER_OFF_BOUND


@pytest.mark.parametrize("how", ["sleep", "stopped beat"])
def test_a_power_off_is_quiet_only_past_the_bound_from_its_latest_record(how: str) -> None:
    at = LAUNCHED + 3 * 60 * MIN
    found = record(sleep(slept_at=at)) if how == "sleep" else beaten(at, Stopped.IDLE)
    assert silence(LAUNCHED, found, at + POWER_OFF_BOUND - MIN) is None
    quiet = silence(LAUNCHED, found, at + POWER_OFF_BOUND)
    assert quiet is not None
    assert (quiet.since, quiet.resting) == (at, True)


def test_the_stopped_beat_after_the_sleep_sets_the_bound() -> None:
    slept = LAUNCHED + 3 * 60 * MIN
    made = beaten(slept + MIN, Stopped.IDLE).model_copy(update={"sleep": sleep(slept_at=slept)})
    assert silence(LAUNCHED, made, slept + POWER_OFF_BOUND) is None
    quiet = silence(LAUNCHED, made, slept + MIN + POWER_OFF_BOUND)
    assert quiet == Silence(slept + MIN, made.beat, True)


def test_a_sleep_from_an_earlier_boot_is_not_a_power_off() -> None:
    found = record(sleep(slept_at=LAUNCHED - 2 * 60 * MIN))
    assert silence(LAUNCHED, found, LAUNCHED + 3 * 60 * MIN) is None
    quiet = silence(LAUNCHED, found, LAUNCHED + 6 * 60 * MIN)
    assert quiet == Silence(LAUNCHED, None)


def test_a_beat_that_is_not_stopped_is_quiet_after_twenty_minutes() -> None:
    at = LAUNCHED + 60 * MIN
    found = beaten(at)
    assert silence(LAUNCHED, found, at + 19 * MIN) is None
    quiet = silence(LAUNCHED, found, at + 20 * MIN)
    assert quiet is not None
    assert quiet.resting is False


def stop(at: datetime, owed: bool = True) -> Recovery:
    return Recovery(launched_at=LAUNCHED, at=at, action=Action.STOP, owed=owed)


def history(*entries: Recovery) -> Recoveries:
    return Recoveries(schema_version="1.0", version=0, entries=entries)


def test_a_stop_whose_notice_is_owed_is_unsent_for_an_hour() -> None:
    at = LAUNCHED + 60 * MIN
    found = history(stop(at))
    assert unsent(found, LAUNCHED, at + RESEND_FOR - MIN) == stop(at)
    assert unsent(found, LAUNCHED, at + RESEND_FOR) is None


def test_a_stop_is_not_unsent_once_noticed_failed_or_for_another_boot() -> None:
    at = LAUNCHED + 60 * MIN
    for later in (Action.NOTICED, Action.FAILED):
        found = history(stop(at), Recovery(launched_at=LAUNCHED, at=at, action=later))
        assert unsent(found, LAUNCHED, at + MIN) is None
    assert unsent(history(stop(at)), LAUNCHED + MIN, at + MIN) is None
    assert unsent(None, LAUNCHED, at) is None


def test_an_entry_stored_without_the_field_owes_nothing() -> None:
    text = (
        '{"schema_version":"1.0","version":0,"entries":[{"launched_at":"2026-12-01T08:00:00Z",'
        '"at":"2026-12-01T09:00:00Z","action":"stop"}]}'
    )
    loaded = Recoveries.model_validate_json(text)
    assert loaded.entries[0].owed is False
    assert unsent(loaded, LAUNCHED, LAUNCHED + 61 * MIN) is None


def test_an_entry_that_owes_nothing_is_stored_without_the_field() -> None:
    at = LAUNCHED + 60 * MIN
    assert "owed" not in stop(at, owed=False).model_dump_json()
    assert '"owed":true' in stop(at).model_dump_json()


def test_the_resent_notice_keeps_the_stopped_key_and_the_time_of_the_stop() -> None:
    at = LAUNCHED + 60 * MIN
    notice = stopped_again(stop(at))
    assert notice.key == "no_heartbeat:20261201T080000Z:stopped"
    assert "stopped the machine at 2026-12-01 09:00 UTC" in notice.text

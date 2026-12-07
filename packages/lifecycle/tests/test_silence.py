"""`silence` and `due` over records alone: the bound for a machine that hangs while powering off,
the owed notices, and the recoveries shape the function before this one loads."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from decide_fixture import record, sleep

from relay_domain.lifecycle import Beat, LifecycleRecord, Stopped
from relay_domain.owed_notices import Owed, OwedNotices
from relay_domain.recoveries import Action, Recovery
from relay_lifecycle.hung import (
    BEAT_SILENT,
    MAX_RESENDS,
    POWER_OFF_BOUND,
    RESEND_FOR,
    Silence,
    due,
    silence,
    stopped_again,
)

HOST_UNITS = Path(__file__).resolve().parents[3] / "infra" / "worker"
LAUNCHED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
SHUTDOWN = timedelta(seconds=90)


def unit_value(unit: str, pattern: str) -> str:
    found = re.search(pattern, (HOST_UNITS / unit).read_text(), re.M)
    assert found is not None, (unit, pattern)
    return found.group(1)


def beaten(at: datetime, stopped: Stopped | None = None) -> LifecycleRecord:
    made = Beat(at=at, host="relay", started_at=at, cycle=1, stopped=stopped)
    return record(beat_at=at).model_copy(update={"beat": made})


def test_the_bound_outlasts_the_worker_stop_and_the_failsafe_power_off() -> None:
    stop = timedelta(seconds=int(unit_value("relay-worker.service", r"^TimeoutStopSec=(\d+)$")))
    down = timedelta(seconds=int(unit_value("relay-failsafe", r"DOWN_AFTER=\$\{[A-Z_]+:-(\d+)\}")))
    step = timedelta(minutes=int(unit_value("relay-failsafe.timer", r"^OnUnitActiveSec=(\d+)min$")))
    assert 2 * stop + SHUTDOWN < POWER_OFF_BOUND
    assert down + 2 * step + SHUTDOWN < POWER_OFF_BOUND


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


def test_a_beat_after_the_sleep_means_the_loop_runs_and_the_ordinary_rule_applies() -> None:
    slept = LAUNCHED + 60 * MIN
    beat_at = slept + 90 * MIN
    made = beaten(beat_at).model_copy(update={"sleep": sleep(slept_at=slept)})
    assert silence(LAUNCHED, made, beat_at + BEAT_SILENT - MIN) is None
    quiet = silence(LAUNCHED, made, beat_at + BEAT_SILENT)
    assert quiet == Silence(beat_at, made.beat, False)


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


def owed(at: datetime, tries: int = 0, launched: datetime = LAUNCHED) -> Owed:
    return Owed(launched_at=launched, at=at, tries=tries)


def book(*entries: Owed) -> OwedNotices:
    return OwedNotices(schema_version="1.0", version=0, entries=entries)


def test_an_owed_stop_is_due_for_an_hour_whatever_the_boot() -> None:
    at = LAUNCHED + 60 * MIN
    found = book(owed(at))
    assert due(found, at + RESEND_FOR - MIN) == owed(at)
    assert due(found, at + RESEND_FOR) is None
    assert due(None, at) is None


def test_an_owed_stop_is_due_until_it_was_sent_again_the_most_times() -> None:
    at = LAUNCHED + 60 * MIN
    assert due(book(owed(at, MAX_RESENDS - 1)), at + MIN) is not None
    assert due(book(owed(at, MAX_RESENDS)), at + MIN) is None


def test_the_oldest_stop_still_due_comes_first() -> None:
    old, new = LAUNCHED + 10 * MIN, LAUNCHED + 20 * MIN
    found = book(owed(old, MAX_RESENDS), owed(new, launched=LAUNCHED + MIN))
    assert due(found, new + MIN) == owed(new, launched=LAUNCHED + MIN)


def test_the_resent_notice_keeps_the_stopped_key_and_the_time_of_the_stop() -> None:
    at = LAUNCHED + 60 * MIN
    notice = stopped_again(owed(at))
    assert notice.key == "no_heartbeat:20261201T080000Z:stopped"
    assert "stopped the machine at 2026-12-01 09:00 UTC" in notice.text


def test_a_recovery_keeps_the_fields_and_actions_the_function_before_it_loads() -> None:
    assert set(Recovery.model_fields) == {"launched_at", "at", "action"}
    assert {action.value for action in Action} == {"stop", "force", "failed", "gave_up"}

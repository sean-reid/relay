from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.lifecycle import (
    PARKED_LIMIT,
    SLOT_LIMIT,
    Alert,
    AlertKind,
    Beat,
    LifecycleRecord,
    Parked,
    RunningSlot,
    Sleep,
    Why,
    still_parked,
)
from relay_domain.schema import PUBLISHED

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
RUN = "0194f5a0-0000-7000-8000-000000000001"
CAP = timedelta(hours=6)
WAKE = T0 + timedelta(hours=1)


def parked(run: str = RUN, version: int = 3) -> Parked:
    return Parked(run_id=run, version=version, why=Why.BACKOFF)


def sleep(**changes: Any) -> Sleep:
    fields: dict[str, Any] = {
        "slept_at": T0,
        "wake_at": WAKE,
        "cutover_at": T0 - timedelta(days=1),
        "parked": (parked(),),
        "release": "v1.4.0",
        "limit_usd": "40.00",
        "status": 0,
        "host_update": "ok",
    }
    return Sleep.model_validate(fields | changes)


def check(
    *,
    run_version: int = 3,
    act: datetime | None = None,
    now: datetime = T0 + timedelta(minutes=5),
    wake_at: datetime | None = WAKE,
    cap: timedelta = CAP,
) -> bool:
    return still_parked(
        parked(),
        sleep(wake_at=wake_at),
        run_version=run_version,
        newest_owner_act=act,
        now=now,
        cap=cap,
    )


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({"run_version": 4}, False),
        ({"run_version": 2}, False),
        ({"act": T0 - timedelta(microseconds=1)}, True),
        ({"act": T0}, False),
        ({"act": T0 + timedelta(microseconds=1)}, False),
        ({"now": T0 - timedelta(microseconds=1)}, False),
        ({"now": T0}, True),
        ({"now": WAKE - timedelta(microseconds=1)}, True),
        ({"now": WAKE}, False),
        ({"now": WAKE + timedelta(seconds=1)}, False),
        ({"wake_at": None, "now": T0 + timedelta(hours=5)}, True),
        ({"wake_at": None, "now": T0 + CAP - timedelta(microseconds=1)}, True),
        ({"wake_at": None, "now": T0 + CAP}, False),
        ({"cap": timedelta(minutes=5), "now": T0 + timedelta(minutes=5)}, False),
        ({"cap": timedelta(minutes=5), "now": T0 + timedelta(minutes=4)}, True),
    ],
)
def test_a_parked_run_stays_parked_while_every_condition_holds(
    changes: dict[str, Any], expected: bool
) -> None:
    assert check(**changes) is expected


def test_a_naive_time_or_a_cap_of_nothing_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="now must be timezone-aware"):
        check(now=datetime(2026, 11, 30, 9, 5))
    with pytest.raises(ValueError, match="newest_owner_act must be timezone-aware"):
        check(act=datetime(2026, 11, 30, 9, 5))
    with pytest.raises(ValueError, match="cap must be more than zero"):
        check(cap=timedelta(0))
    with pytest.raises(ValueError, match="cap must be more than zero"):
        check(cap=timedelta(seconds=-1))


def test_one_failed_condition_is_enough() -> None:
    assert not check(run_version=4, act=T0 + timedelta(seconds=1), now=WAKE)


def test_a_sleep_holds_at_most_the_bound_of_parked_runs() -> None:
    runs = tuple(parked(f"0194f5a0-0000-7000-8000-{i:012d}") for i in range(PARKED_LIMIT))
    assert len(sleep(parked=runs).parked) == PARKED_LIMIT
    over = (*runs, parked(f"0194f5a0-0000-7000-8000-{PARKED_LIMIT:012d}"))
    with pytest.raises(ValidationError):
        sleep(parked=over)


def test_a_sleep_may_wake_the_moment_it_sleeps_and_status_spans_a_byte() -> None:
    assert sleep(wake_at=T0).wake_at == T0
    assert (sleep(status=0).status, sleep(status=255).status) == (0, 255)


def test_a_parked_run_id_is_at_most_64_characters() -> None:
    assert parked("a" * 64).run_id == "a" * 64
    with pytest.raises(ValidationError):
        parked("a" * 65)


def test_a_run_is_parked_once() -> None:
    with pytest.raises(ValidationError, match="once"):
        sleep(parked=(parked(), parked(version=4)))


@pytest.mark.parametrize(
    "changes",
    [
        {"release": "latest; rm -rf"},
        {"release": "main"},
        {"limit_usd": "-1"},
        {"limit_usd": 40.0},
        {"host_update": "mostly"},
        {"wake_at": datetime(2026, 11, 30, 10, 0)},
        {"note": "free text"},
        {"status": -1},
        {"status": 256},
        {"wake_at": T0 - timedelta(seconds=1)},
    ],
)
def test_a_sleep_refuses_what_is_not_a_closed_value(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        sleep(**changes)


@pytest.mark.parametrize(
    "release", ["abc1234", "0123456789abcdef0123456789abcdef01234567", "1.2.3"]
)
def test_a_release_is_a_commit_or_a_tag(release: str) -> None:
    assert sleep(release=release).release == release


@pytest.mark.parametrize(
    "fields",
    [
        {"host": "has space"},
        {"boot": "has space"},
        {"cycle": -1},
        {"started_at": datetime(2026, 11, 30, 8, 0)},
        {"host": ""},
        {"step": "Has Capitals"},
        {"stopped": "crashed"},
    ],
)
def test_a_beat_refuses_free_text(fields: dict[str, Any]) -> None:
    base: dict[str, Any] = {"at": T0, "host": "mac", "started_at": T0, "cycle": 0}
    with pytest.raises(ValidationError):
        Beat.model_validate(base | fields)


def test_an_alert_is_a_closed_kind_and_a_short_key() -> None:
    assert Alert(kind=AlertKind.NO_HEARTBEAT, at=T0, key="beat:1").key == "beat:1"
    with pytest.raises(ValidationError):
        Alert.model_validate({"kind": "other", "at": T0, "key": "a"})
    with pytest.raises(ValidationError):
        Alert(kind=AlertKind.START_FAILED, at=T0, key="two words")


def test_a_record_round_trips_through_json() -> None:
    record = LifecycleRecord(
        schema_version="1.0",
        version=2,
        sleep=sleep(),
        beat=Beat(at=T0, host="mac", started_at=T0, cycle=3, boot="boot-1", step="carry"),
        alert=Alert(kind=AlertKind.START_FAILED, at=T0, key="start-1"),
        written_at=T0,
    )
    assert LifecycleRecord.model_validate_json(record.model_dump_json()) == record
    assert '"limit_usd":"40.00"' in record.model_dump_json()


def test_the_record_is_published_as_a_schema() -> None:
    assert PUBLISHED["lifecycle-record"] is LifecycleRecord


def running(n: int = 0, **changes: Any) -> dict[str, Any]:
    return {
        "run_id": f"run-{n:04d}",
        "step": "carry",
        "started_at": T0,
        "limit_seconds": 3600.0,
    } | changes


def test_a_beat_written_before_slots_existed_loads_with_none() -> None:
    old = '{"at":"2026-11-30T09:00:00Z","host":"mac","started_at":"2026-11-30T09:00:00Z","cycle":3}'
    assert Beat.model_validate_json(old).slots == ()


def test_a_beat_with_no_slots_stores_no_slots_key() -> None:
    beat = Beat(at=T0, host="mac", started_at=T0, cycle=3)
    assert "slots" not in beat.model_dump_json()
    with_one = beat.model_copy(update={"slots": (RunningSlot(**running()),)})
    assert Beat.model_validate_json(with_one.model_dump_json()) == with_one


def test_a_beat_holds_at_most_the_slot_limit_and_one_slot_per_run() -> None:
    base: dict[str, Any] = {"at": T0, "host": "mac", "started_at": T0, "cycle": 0}
    full = [running(n) for n in range(SLOT_LIMIT)]
    assert len(Beat.model_validate(base | {"slots": full}).slots) == SLOT_LIMIT
    with pytest.raises(ValidationError):
        Beat.model_validate(base | {"slots": [*full, running(SLOT_LIMIT)]})
    with pytest.raises(ValidationError):
        Beat.model_validate(base | {"slots": [running(1), running(1)]})


@pytest.mark.parametrize(
    "fields",
    [
        {"limit_seconds": 0},
        {"limit_seconds": 49 * 3600.0},
        {"limit_seconds": float("inf")},
        {"step": "Has Capitals"},
        {"started_at": datetime(2026, 11, 30, 8, 0)},
    ],
)
def test_a_running_slot_refuses_what_is_not_a_step_or_a_limit(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RunningSlot.model_validate(running(**fields))

"""The loop's memory of damaged runs, and what counts as damage."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from relay_controller.damage import (
    DAMAGED,
    PARK_AFTER,
    WAIT_LIMIT,
    Damage,
    Kind,
    damage_kind,
)
from relay_domain.manifest import RunManifest
from relay_store.errors import (
    DamagedManifestError,
    DamagedRecordError,
    StoreUnavailableError,
    UnknownInputsError,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
RUN = "0194f5a0-0000-7000-8000-000000000001"


def opened(root: Path) -> Damage:
    return Damage.open(root, print)


def test_a_run_is_parked_once_it_was_found_damaged_twice_half_an_hour_apart(
    tmp_path: Path,
) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    assert damage.parked(RUN, 3) is None
    assert damage.waiting(T0)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0 + PARK_AFTER - timedelta(minutes=1))
    assert damage.parked(RUN, 3) is None
    damage.seen(RUN, 3, Kind.UNREADABLE, T0 + PARK_AFTER)
    assert damage.parked(RUN, 3) is not None
    assert not damage.waiting(T0 + PARK_AFTER)


def test_a_record_that_changed_starts_the_count_again_and_ends_the_park(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0 + PARK_AFTER)
    assert damage.parked(RUN, 4) is None
    damage.seen(RUN, 4, Kind.UNREADABLE, T0 + 2 * PARK_AFTER)
    assert damage.parked(RUN, 3) is None
    assert damage.parked(RUN, 4) is None
    assert damage.waiting(T0 + 2 * PARK_AFTER)


def test_the_park_and_the_told_flag_survive_a_restart(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, None, Kind.NEWER, T0)
    damage.seen(RUN, None, Kind.NEWER, T0 + PARK_AFTER)
    assert list(damage.untold()) == [RUN]
    damage.told(RUN)
    again = opened(tmp_path)
    assert again.parked(RUN, None) is not None
    assert again.untold() == {}


def test_a_success_or_a_run_that_is_gone_forgets_the_damage(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    damage.cleared(RUN)
    assert not damage.waiting(T0)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    damage.keep(set())
    assert not damage.waiting(T0)
    assert not (tmp_path / DAMAGED).read_text().count(RUN)


def test_a_failure_long_ago_does_not_hold_the_loop_up(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    assert damage.waiting(T0 + WAIT_LIMIT)
    assert not damage.waiting(T0 + WAIT_LIMIT + timedelta(seconds=1))


def test_a_file_that_cannot_be_read_starts_the_memory_empty_and_says_so(tmp_path: Path) -> None:
    (tmp_path / DAMAGED).parent.mkdir(parents=True)
    (tmp_path / DAMAGED).write_text("{")
    said: list[str] = []
    damage = Damage.open(tmp_path, said.append)
    assert damage.ripe() == {}
    assert said


def test_the_memory_is_a_file_of_its_own_and_not_the_loop_state(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    assert (tmp_path / DAMAGED).name == "damaged.json"
    assert json.loads((tmp_path / DAMAGED).read_text())["runs"][RUN]["version"] == 3
    assert not (tmp_path / "loop" / "state.json").exists()


def validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        RunManifest.model_validate({"from_the_controller": 1})
    return caught.value


def test_a_store_read_that_found_a_bad_record_is_damage_and_says_what_kind() -> None:
    assert damage_kind(DamagedManifestError("x", newer=True)) is Kind.NEWER
    assert damage_kind(DamagedManifestError("x")) is Kind.UNREADABLE
    assert damage_kind(DamagedRecordError("x")) is Kind.UNREADABLE
    assert damage_kind(UnknownInputsError("gone")) is Kind.UNREADABLE


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("full"),
        OSError("disk"),
        StoreUnavailableError("away"),
        ValueError("x"),
        json.JSONDecodeError("bad", "{", 0),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
        validation_error(),
    ],
)
def test_a_failure_that_no_store_read_raised_is_not_damage(error: Exception) -> None:
    assert damage_kind(error) is None


def test_an_entry_from_another_release_is_dropped_at_the_start(tmp_path: Path) -> None:
    old = Damage.open(tmp_path, print, "v1.0.0")
    old.seen(RUN, 3, Kind.NEWER, T0)
    old.seen(RUN, 3, Kind.NEWER, T0 + PARK_AFTER)
    assert Damage.open(tmp_path, print, "v1.0.0").parked(RUN, 3) is not None
    fresh = Damage.open(tmp_path, print, "v1.1.0")
    assert fresh.parked(RUN, 3) is None
    assert not fresh.waiting(T0)
    assert Damage.open(tmp_path, print, "v1.0.0").parked(RUN, 3) is None


def test_a_sighting_after_a_long_gap_is_not_paired_with_the_old_one(tmp_path: Path) -> None:
    damage = opened(tmp_path)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0)
    damage.seen(RUN, 3, Kind.UNREADABLE, T0 + timedelta(days=3))
    assert damage.parked(RUN, 3) is None
    assert damage.waiting(T0 + timedelta(days=3))
    damage.seen(RUN, 3, Kind.UNREADABLE, T0 + timedelta(days=3) + PARK_AFTER)
    assert damage.parked(RUN, 3) is not None

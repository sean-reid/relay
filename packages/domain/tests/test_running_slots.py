import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.lifecycle import Beat, LifecycleRecord
from relay_domain.running_slots import (
    BEAT_SILENT,
    SLOT_LIMIT,
    RunningSlot,
    RunningSlots,
    SlotWait,
    current_slots,
)

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def running(n: int = 0, **changes: Any) -> dict[str, Any]:
    return {
        "run_id": f"run-{n:04d}",
        "step": "carry",
        "started_at": T0,
        "limit_seconds": 3600.0,
    } | changes


def record(*slots: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "1.0", "at": T0, "host": "mac", "slots": list(slots)}


def test_a_beat_has_no_slots_field_so_every_release_loads_it() -> None:
    assert "slots" not in Beat.model_fields
    with pytest.raises(ValidationError):
        Beat.model_validate(
            {"at": T0, "host": "mac", "started_at": T0, "cycle": 1, "slots": [running()]}
        )


def test_a_record_round_trips_through_json() -> None:
    made = RunningSlots.model_validate(record(running(1), running(2)))
    assert RunningSlots.model_validate_json(made.model_dump_json()) == made


def test_a_record_holds_at_most_the_slot_limit_and_one_slot_per_run() -> None:
    full = [running(n) for n in range(SLOT_LIMIT)]
    assert len(RunningSlots.model_validate(record(*full)).slots) == SLOT_LIMIT
    with pytest.raises(ValidationError):
        RunningSlots.model_validate(record(*full, running(SLOT_LIMIT)))
    with pytest.raises(ValidationError):
        RunningSlots.model_validate(record(running(1), running(1)))


def test_a_run_may_hold_several_slots_when_each_names_its_task() -> None:
    first = running(1)
    made = RunningSlots.model_validate(
        record(first, running(1, task_id="parse"), running(1, task_id="lint"))
    )
    assert [slot.task_id for slot in made.slots] == [None, "parse", "lint"]
    assert RunningSlots.model_validate_json(made.model_dump_json()) == made
    for twice in (
        (running(1, task_id="parse"), running(1, task_id="parse")),
        (first, running(1)),
    ):
        with pytest.raises(ValidationError):
            RunningSlots.model_validate(record(*twice))


def test_a_slot_or_wait_without_a_task_dumps_no_task_key() -> None:
    wait = {"run_id": "run-0001", "reason": "full", "since": T0}
    made = RunningSlots.model_validate(record(running(1)) | {"waiting": [wait]})
    dumped = json.loads(made.model_dump_json())
    assert "task_id" not in dumped["slots"][0]
    assert "task_id" not in dumped["waiting"][0]
    named = RunningSlot.model_validate(running(1, task_id="parse"))
    assert json.loads(named.model_dump_json())["task_id"] == "parse"


def test_a_wait_may_name_a_task() -> None:
    wait = {"run_id": "run-0001", "task_id": "parse", "reason": "full", "since": T0}
    assert SlotWait.model_validate(wait).task_id == "parse"
    with pytest.raises(ValidationError):
        SlotWait.model_validate(wait | {"task_id": "Not A Slug"})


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


def beaten(at: datetime, started: datetime = T0) -> LifecycleRecord:
    return LifecycleRecord(
        schema_version="1.0",
        written_at=at,
        version=0,
        beat=Beat(at=at, host="mac", started_at=started, cycle=1),
    )


def test_a_list_counts_only_from_this_boot_and_while_fresh() -> None:
    now = T0 + timedelta(minutes=10)
    made = RunningSlots.model_validate(record(running()) | {"at": now - timedelta(minutes=1)})
    assert current_slots(T0, beaten(now), made, now) == made
    assert current_slots(now, beaten(now), made, now) is None
    assert current_slots(T0, beaten(now), None, now) is None
    assert current_slots(T0, None, made, now) is None
    later = made.at + BEAT_SILENT
    assert current_slots(T0, beaten(later - timedelta(seconds=1)), made, later) is None


def test_a_wait_names_a_run_and_a_reason() -> None:
    wait = SlotWait(run_id="run-0001", reason="waiting for a slot: 2 running, none ahead", since=T0)
    made = RunningSlots.model_validate(record() | {"waiting": [wait]})
    assert made.waiting == (wait,)
    with pytest.raises(ValidationError):
        SlotWait(run_id="run-0001", reason="", since=T0)


def test_a_newer_release_may_add_keys_at_every_level() -> None:
    wait = {"run_id": "run-0002", "reason": "waiting", "since": T0, "queue": 3}
    stored = record(running(1, lane="fast")) | {"waiting": [wait], "gpu": "none"}
    text = json.dumps(stored, default=lambda value: value.isoformat())
    loaded = RunningSlots.model_validate_json(text)
    assert [slot.run_id for slot in loaded.slots] == ["run-0001"]
    assert [each.run_id for each in loaded.waiting] == ["run-0002"]

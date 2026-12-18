from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.lifecycle import Beat
from relay_domain.running_slots import SLOT_LIMIT, RunningSlot, RunningSlots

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

"""The slots running at a heartbeat reach the heartbeat file and the lifecycle beat."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from relay_controller.heartbeat import Beacon, Heartbeat
from relay_controller.lifebeat import beat_of
from relay_controller.loop_state import HEARTBEAT
from relay_domain.lifecycle import SLOT_LIMIT, RunningSlot

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def slot(run_id: str, minutes: int, limit: float = 3600.0) -> RunningSlot:
    return RunningSlot(
        run_id=run_id,
        step="carry",
        started_at=NOW - timedelta(minutes=minutes),
        limit_seconds=limit,
    )


def test_two_slots_go_from_the_beacon_through_the_file_to_the_beat(tmp_path: Path) -> None:
    older, newer = slot("run-aaaa", 90, 7200.0), slot("run-bbbb", 10)
    beacon = Beacon(tmp_path, lambda: NOW, print, 7, running=lambda: (newer, older))
    beacon.between(3, "carry run-b")
    written = json.loads((tmp_path / HEARTBEAT).read_text())
    assert [(s["run_id"], s["limit_seconds"]) for s in written["slots"]] == [
        ("run-aaaa", 7200.0),
        ("run-bbbb", 3600.0),
    ]
    beat = beat_of(Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text()), NOW)
    assert beat.slots == (older, newer)


def test_no_slot_leaves_the_file_and_the_beat_as_they_were(tmp_path: Path) -> None:
    Beacon(tmp_path, lambda: NOW, print, 7, running=lambda: ()).between(3, "idle")
    assert "slots" not in json.loads((tmp_path / HEARTBEAT).read_text())
    heartbeat = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    assert beat_of(heartbeat, NOW).slots == ()


def test_more_slots_than_the_contract_holds_keep_the_oldest(tmp_path: Path) -> None:
    many = tuple(slot(f"run-{n:04d}", n + 1) for n in range(SLOT_LIMIT + 4))
    Beacon(tmp_path, lambda: NOW, print, 7, running=lambda: many).between(1, "x")
    heartbeat = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    assert len(heartbeat.slots) == SLOT_LIMIT
    assert heartbeat.slots[0].run_id == f"run-{SLOT_LIMIT + 3:04d}"

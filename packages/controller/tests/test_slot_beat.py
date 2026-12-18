"""The slots running at a heartbeat reach the heartbeat file and the lifecycle store."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from relay_controller.heartbeat import Beacon, Heartbeat
from relay_controller.lifebeat import LifeBeats, beat_of
from relay_controller.loop_state import HEARTBEAT
from relay_domain.running_slots import SLOT_LIMIT, RunningSlot, SlotWait
from relay_store.local import LocalStore
from relay_store.local_lifecycle import LocalLifecycle

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def slot(run_id: str, minutes: int, limit: float = 3600.0) -> RunningSlot:
    return RunningSlot(
        run_id=run_id,
        step="carry",
        started_at=NOW - timedelta(minutes=minutes),
        limit_seconds=limit,
    )


class Counting(LocalLifecycle):
    def __init__(self, store: LocalStore) -> None:
        super().__init__(store)
        self.listed = 0

    def running_slots(self, running: object) -> None:
        self.listed += 1
        super().running_slots(running)  # type: ignore[arg-type]


def heartbeat(*slots: RunningSlot) -> Heartbeat:
    return Heartbeat(
        at=NOW, pid=1, host="box", cycle=1, last="x", limit_seconds=60, started_at=NOW, slots=slots
    )


def test_two_slots_go_from_the_beacon_through_the_file_to_the_store(tmp_path: Path) -> None:
    older, newer = slot("run-aaaa", 90, 7200.0), slot("run-bbbb", 10)
    beacon = Beacon(tmp_path, lambda: NOW, print, 7, running=lambda: (newer, older))
    beacon.between(3, "carry run-bbbb")
    written = json.loads((tmp_path / HEARTBEAT).read_text())
    assert [(s["run_id"], s["limit_seconds"]) for s in written["slots"]] == [
        ("run-aaaa", 7200.0),
        ("run-bbbb", 3600.0),
    ]
    seen = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    lifecycle = Counting(LocalStore(tmp_path / "store"))
    LifeBeats(lifecycle, lambda: NOW, print)(seen)
    stored = lifecycle.slots()
    assert stored is not None
    assert stored.slots == (older, newer)
    assert stored.at == NOW
    record = lifecycle.read()
    assert record is not None
    assert record.beat is not None
    assert "slots" not in record.beat.model_dump_json()


def test_the_item_is_rewritten_empty_once_when_the_last_slot_ends(tmp_path: Path) -> None:
    lifecycle = Counting(LocalStore(tmp_path))
    beats = LifeBeats(lifecycle, lambda: NOW, print)
    beats(heartbeat())
    assert lifecycle.listed == 1
    beats(heartbeat())
    assert lifecycle.listed == 1
    beats(heartbeat(slot("run-aaaa", 5)))
    beats(heartbeat(slot("run-aaaa", 5)))
    assert lifecycle.listed == 3
    beats(heartbeat())
    beats(heartbeat())
    assert lifecycle.listed == 4
    stored = lifecycle.slots()
    assert stored is not None
    assert stored.slots == ()


def test_a_failed_write_of_the_slots_is_told_once_and_never_reaches_the_loop(
    tmp_path: Path,
) -> None:
    class Broken(Counting):
        def running_slots(self, running: object) -> None:
            raise OSError("away")

    said: list[str] = []
    beats = LifeBeats(Broken(LocalStore(tmp_path)), lambda: NOW, said.append)
    beats(heartbeat(slot("run-aaaa", 5)))
    beats(heartbeat(slot("run-aaaa", 5)))
    assert len(said) == 1


def test_the_timers_beat_is_built_without_slots() -> None:
    beat = beat_of(heartbeat(slot("run-aaaa", 5)), NOW)
    assert "slots" not in beat.model_dump_json()


def test_more_slots_than_the_contract_holds_keep_the_oldest(tmp_path: Path) -> None:
    many = tuple(slot(f"run-{n:04d}", n + 1) for n in range(SLOT_LIMIT + 4))
    Beacon(tmp_path, lambda: NOW, print, 7, running=lambda: many).between(1, "x")
    seen = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    assert len(seen.slots) == SLOT_LIMIT
    assert seen.slots[0].run_id == f"run-{SLOT_LIMIT + 3:04d}"


def test_a_waiting_run_goes_from_the_beacon_through_the_file_to_the_store(tmp_path: Path) -> None:
    waits = (
        SlotWait(run_id="run-bbbb", reason="waiting for a slot: 1 running, none ahead", since=NOW),
    )
    beacon = Beacon(tmp_path, lambda: NOW, print, 7, waiting=lambda: waits)
    beacon.between(3, "waiting")
    seen = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    lifecycle = Counting(LocalStore(tmp_path / "store"))
    LifeBeats(lifecycle, lambda: NOW, print)(seen)
    stored = lifecycle.slots()
    assert stored is not None
    assert stored.waiting == waits


def test_a_list_that_cannot_be_built_leaves_the_beat_written_without_it(tmp_path: Path) -> None:
    def broken() -> tuple[RunningSlot, ...]:
        raise RuntimeError("away")

    said: list[str] = []
    beacon = Beacon(tmp_path, lambda: NOW, said.append, 7, running=broken, waiting=broken)  # type: ignore[arg-type]
    beacon.between(3, "carry")
    seen = Heartbeat.model_validate_json((tmp_path / HEARTBEAT).read_text())
    assert (seen.cycle, seen.slots, seen.waiting) == (3, (), ())
    assert len(said) == 2

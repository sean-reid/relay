"""The month hold's release never lifts a pause the owner made after it looked."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from relay_controller.notices import FileNotifier
from relay_domain.control import StoreControl
from relay_domain.events import Actor, ActorKind
from relay_store.backend import file_backend
from relay_store.control import ControlRecords
from relay_worker.month_hold import MONTH_ACTOR, MonthHold

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
NOVEMBER = datetime(2026, 11, 20, tzinfo=UTC)
DECEMBER = NOVEMBER + timedelta(days=20)


class PausedAfterReading:
    """A control whose first read is followed at once by the owner's pause."""

    def __init__(self, control: ControlRecords) -> None:
        self._control = control
        self._raced = False

    def store_control(self) -> StoreControl:
        read = self._control.store_control()
        if not self._raced:
            self._raced = True
            self._control.set_store(True, OWNER, DECEMBER)
        return read

    def __getattr__(self, name: str) -> Any:
        return getattr(self._control, name)


def test_a_pause_made_between_the_release_reading_and_writing_stays(tmp_path: Path) -> None:
    control = file_backend(tmp_path).control
    control.set_store(True, MONTH_ACTOR, NOVEMBER)
    hold = MonthHold(
        PausedAfterReading(control),
        FileNotifier(tmp_path),
        tmp_path / "loop" / "notices.jsonl",
        10**9,
        1,
        lambda month: 0,
        lambda line: None,
    )
    hold.start(DECEMBER)
    held = control.store_control()
    assert held.paused
    assert held.changed_by == OWNER

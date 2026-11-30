"""A watcher's machine: a store, injected wall and monotonic clocks, and a channel that records."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from recording_channel import RecordingChannel

from relay_controller.watching import Watcher
from relay_store.backend import Backend, file_backend

NOW = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
HOST = "this-mac"
INTERVAL = 60.0


class Clocks:
    """Wall and monotonic time that move together, and `suspend`, which moves only the wall."""

    def __init__(self, wall: datetime = NOW) -> None:
        self.now = wall
        self.ticks = 1000.0

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.ticks

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.ticks += seconds

    def suspend(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def beat_fields(**given: Any) -> dict[str, Any]:
    """A heartbeat with every required field; `given` replaces them, and None removes one."""
    fields: dict[str, Any] = {
        "at": NOW.isoformat(),
        "pid": 4242,
        "host": HOST,
        "cycle": 7,
        "last": "carry run-1",
        "limit_seconds": 600,
    }
    fields.update(given)
    return {name: value for name, value in fields.items() if value is not None}


def write_beat(root: Path, **given: Any) -> None:
    path = root / "loop" / "heartbeat.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(beat_fields(**given)) + "\n")


def tree(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*")}


@dataclass
class Station:
    root: Path
    backend: Backend
    clocks: Clocks = field(default_factory=Clocks)
    channel: RecordingChannel = field(default_factory=RecordingChannel)
    alive: set[int] = field(default_factory=lambda: {4242})
    said: list[str] = field(default_factory=list)

    def watcher(self, channel: bool = True, settle: bool = False) -> Watcher:
        """A new watcher, as a restarted process would have; `False` for none."""
        chosen = self.channel if channel else None
        return Watcher(
            self.root,
            self.backend.outbox,
            chosen,
            clock=self.clocks.wall,
            monotonic=self.clocks.monotonic,
            interval=INTERVAL,
            say=self.said.append,
            host=HOST,
            is_alive=self.is_alive,
            settle=settle,
        )

    @property
    def is_alive(self) -> Callable[[int], bool]:
        return lambda pid: pid in self.alive


def station(tmp_path: Path) -> Station:
    root = tmp_path / "store"
    root.mkdir()
    return Station(root, file_backend(root))

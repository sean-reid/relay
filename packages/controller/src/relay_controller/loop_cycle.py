"""What one cycle of the controller loop leaves behind, and how long the loop rests after it."""

import contextlib
import fcntl
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from relay_controller.loop_steps import RunView
from relay_controller.session import ControllerError
from relay_domain.runs import RunRecord
from relay_domain.work import Month


@dataclass
class Cycle:
    progress: bool = False
    wakes: list[datetime] = field(default_factory=list)
    last: str = "nothing to do"
    listed: bool = True
    live: set[str] = field(default_factory=set)
    views: dict[str, tuple[RunRecord, RunView]] = field(default_factory=dict)
    stale: set[str] = field(default_factory=set)
    parked: set[str] = field(default_factory=set)
    crowded: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Judged:
    """The views the loop's `due` judges, by run id, at `now` with the month's hold."""

    now: datetime
    month: Month
    views: dict[str, RunView]


def pause_after(cycle: Cycle, now: datetime, interval: float) -> float:
    """Zero after a cycle that did something, else until the next thing is due, at most `interval`."""
    if cycle.progress:
        return 0.0
    due = min(cycle.wakes, default=None)
    return interval if due is None else min(max((due - now).total_seconds(), 0.0), interval)


@contextlib.contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """The loop lock: a second loop on the store fails at once. The lock dies with the process."""
    with path.open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControllerError(
                f"another controller loop is already working this store ({path} is held)"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)

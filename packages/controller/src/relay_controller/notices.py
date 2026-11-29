"""Telling the owner that a task keeps failing for reasons that are not its own."""

import contextlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

NOTICES = Path("loop") / "notices.jsonl"


@dataclass(frozen=True)
class Notice:
    """One task's repeated infrastructure failures. `reason` is the controller's own words."""

    run_id: str
    task_id: str
    reason: str
    count: int
    at: datetime


class Notifier(Protocol):
    """Hears of a task that keeps failing. A crash between a task's move and its notice loses that one notice."""

    def notify(self, notice: Notice) -> None: ...


class FileNotifier:
    """Appends one JSON line per notice under the store root. It never raises."""

    def __init__(self, root: Path) -> None:
        self.path = root / NOTICES

    def notify(self, notice: Notice) -> None:
        line = json.dumps({**asdict(notice), "at": notice.at.isoformat()}, sort_keys=True)
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")

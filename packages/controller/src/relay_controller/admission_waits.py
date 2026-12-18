"""When each waiting step was first refused room, kept in `loop/waiting.json` so a restart does
not start every wait over."""

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from relay_controller.loop_state import write_atomically
from relay_domain.events import UtcDatetime

WAITING = Path("loop") / "waiting.json"


class WaitingFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    waits: dict[str, UtcDatetime] = {}


class Waits:
    """The wait starts on disk under `root`, written when they change."""

    def __init__(self, root: Path, say: Callable[[str], None]) -> None:
        self._path = root / WAITING
        self._say = say
        self._known: dict[str, datetime] | None = {}
        self._told = False

    def load(self, now: datetime) -> dict[str, datetime]:
        """The starts the file holds, none later than `now`; none at all when it cannot be read."""
        try:
            data = WaitingFile.model_validate_json(self._path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            self._say(f"loop: {WAITING.name} cannot be read, so waits are counted from now")
            self._known = None
            return {}
        self._known = dict(data.waits)
        return {run_id: min(since, now) for run_id, since in data.waits.items()}

    def sync(self, waiting: Mapping[str, datetime]) -> None:
        """Write `waiting` when it differs from what was last written or loaded; a file that could
        not be read is replaced."""
        if self._known is not None and dict(waiting) == self._known:
            return
        try:
            write_atomically(
                self._path, WaitingFile(waits=dict(waiting)).model_dump_json(indent=2) + "\n"
            )
        except OSError as error:
            if not self._told:
                self._say(f"loop: {WAITING.name} was not saved ({type(error).__name__})")
                self._told = True
            return
        self._known = dict(waiting)
        self._told = False

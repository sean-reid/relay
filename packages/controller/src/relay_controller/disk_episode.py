"""The stretch of time the worker's disk has been short, kept under the store root."""

import contextlib
import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.loop_state import LOOP

EPISODE = LOOP / "disk-episode.json"
SETTLED = timedelta(minutes=30)
SIZE = 256


class DiskEpisode:
    """One episode, so that the owner's phone hears of a short disk once, restarts included.

    It begins when work stops for the disk. It ends once the disk has had room for `SETTLED`
    with no work stopped for it. The record is `SIZE` bytes, made at the start and written over
    in place, so that writing it on a full disk takes no new space. A write that fails is kept
    in memory and tried again at the next call.
    """

    def __init__(self, root: Path, clock: Callable[[], datetime]) -> None:
        self._path = root / EPISODE
        self._clock = clock
        self._held = _read(self._path)
        self._saved = self._held
        if not self._path.exists():
            with contextlib.suppress(OSError):
                _write(self._path, "{}")

    def short(self) -> None:
        """Work stopped, or is still stopped, because the disk is short."""
        self._keep((self.began() or self._clock(), None))

    def low(self) -> None:
        """The disk lacks the room that would let the episode in force end."""
        began = self.began()
        if began is not None:
            self._keep((began, None))

    def room(self) -> None:
        """The disk has that room."""
        if self.began() is not None and self._held is not None:
            began, room_since = self._held
            self._keep((began, room_since or self._clock()))

    def began(self) -> datetime | None:
        """When the episode in force began, or None when there is none."""
        held = self._held
        if held is None:
            return None
        began, room_since = held
        if room_since is not None and self._clock() - room_since >= SETTLED:
            return None
        return began

    def _keep(self, held: tuple[datetime, datetime | None]) -> None:
        self._held = held
        if held == self._saved:
            return
        began, room_since = held
        text = json.dumps(
            {
                "began": began.isoformat(),
                "room_since": None if room_since is None else room_since.isoformat(),
            }
        )
        try:
            _write(self._path, text)
        except OSError:
            return
        self._saved = held


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.pwrite(handle, text.ljust(SIZE).encode(), 0)
        os.fsync(handle)
    finally:
        os.close(handle)


def _read(path: Path) -> tuple[datetime, datetime | None] | None:
    try:
        found = json.loads(path.read_text("utf-8"))
        began = datetime.fromisoformat(found["began"])
        room = found["room_since"]
        room_since = None if room is None else datetime.fromisoformat(room)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if began.tzinfo is None or (room_since is not None and room_since.tzinfo is None):
        return None
    return began, room_since

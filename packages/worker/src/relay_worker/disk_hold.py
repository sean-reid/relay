"""Holding every run while the data volume is full."""

import shutil
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.crashes import is_disk_full
from relay_controller.holds import Hold
from relay_controller.notices import Notice, Notifier
from relay_domain.runs import RunRecord

DISK_REASON = "the worker's disk is full, so runs wait until space is freed"
DISK_DETAIL = "the worker's disk is full, so the attempt was set aside until space is freed"
RECHECK = timedelta(minutes=1)
# relay-disk warns once the volume is over 80 percent used, so a hold ends where that warning does.
FREE_AGAIN = 0.20

Free = Callable[[], float]


def free_fraction(path: Path) -> Free:
    """The share of the volume under `path` that is free to the worker."""

    def read() -> float:
        usage = shutil.disk_usage(path)
        return 1.0 if usage.total == 0 else usage.free / usage.total

    return read


class DiskHold:
    """Holds every run after a step ended because the disk was full, until free space is back.

    The volume is read at each carry while the hold lasts, and the hold ends once at least a fifth
    of it is free. The owner hears once per episode.
    """

    def __init__(self, notifier: Notifier, free: Free, say: Callable[[str], None]) -> None:
        self._notifier = notifier
        self._free = free
        self._say = say
        self._full = False
        self._told = False

    def failed(self) -> None:
        """A step ended because the disk was full."""
        self._full = True

    def step_failed(self, error: Exception) -> bool:
        """A step of a run raised: arm the hold when the disk is full, and say it was handled."""
        if not is_disk_full(error):
            return False
        self.failed()
        return True

    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if not self._full:
            return None
        if self._free() >= FREE_AGAIN:
            self._full = self._told = False
            self._say("loop: the worker's disk has room again")
            return None
        if not self._told:
            self._told = True
            self._say(f"loop: {DISK_REASON}")
            try:
                self._notifier.notify(Notice(run.run_id, "", DISK_REASON, 1, now))
            except Exception as error:
                self._say(f"loop: the notice was not delivered ({type(error).__name__})")
        return Hold(DISK_REASON, now + RECHECK)

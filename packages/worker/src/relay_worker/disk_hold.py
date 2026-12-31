"""Holding every run while the worker's disk is full."""

import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from relay_controller.crashes import DISK_FULL_ATTEMPT, is_disk_full, seen_short
from relay_controller.disk_episode import DiskEpisode
from relay_controller.holds import Hold
from relay_controller.host_room import ENTER_BELOW, FREE_AGAIN
from relay_controller.notices import Notice, Notifier
from relay_domain.runs import RunRecord
from relay_worker.hold_lock import synchronized

DISK_REASON = "the worker's disk is full, so runs wait until space is freed"
SHORT_REASON = "the worker's disk ran short, so containers were stopped"
DISK_DETAIL = DISK_FULL_ATTEMPT
RECHECK = timedelta(minutes=1)
TELL_AGAIN = timedelta(hours=6)

Free = Callable[[], float]


class DiskHold:
    """Holds every run once a step ended because the disk was full, or a carry finds under 5
    percent of a volume free, until at least a fifth of every volume is free.

    `free` is the smallest free share among the volumes that can fill. It is read at each carry,
    so a worker that restarted while the disk was full holds again before an attempt starts. The
    owner hears when the hold begins and again every six hours while it lasts. A container
    stopped for a short disk is told of even when its removal has already freed the space.
    `episode` hears of a hold, and of a stop that no container accounts for.
    """

    def __init__(
        self,
        notifier: Notifier,
        free: Free,
        say: Callable[[str], None],
        episode: DiskEpisode | None = None,
    ) -> None:
        self._episode = episode
        self._notifier = notifier
        self._free = free
        self._say = say
        self._full = False
        self._told: datetime | None = None
        self._short = False
        self._short_told: datetime | None = None
        self._lock = threading.RLock()

    @synchronized
    def failed(self) -> None:
        """A step ended because the disk was full."""
        self._full = True

    def _low(self) -> bool:
        return self._free() < FREE_AGAIN

    @synchronized
    def attempt_failed(self, error: Exception) -> bool:
        """Whether an attempt's error says the disk is full while a volume is under the release
        threshold, which arms the hold. Any other failure is counted as usual."""
        short = seen_short(error)
        if short is not None:
            self._short = True
        elif not self._low() or not is_disk_full(error, lambda: self._free() < ENTER_BELOW):
            return False
        self.failed()
        if short is None or short.unattributed:
            self._stopped()
        return True

    @synchronized
    def step_failed(self, run_id: str, error: Exception) -> bool:
        """Whether a run's step raised because the disk is full, which arms the hold and is
        handled here, so the loop does not back the run off."""
        if not self.attempt_failed(error):
            return False
        self._say(f"loop: run {run_id} stopped on a full disk ({type(error).__name__})")
        return True

    @synchronized
    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if self._short:
            self._short = False
            if self._short_told is None or now - self._short_told >= TELL_AGAIN:
                self._short_told = now
                self._tell(run, SHORT_REASON, now)
        if not self._full and self._free() < ENTER_BELOW:
            self._full = True
        if not self._full:
            return None
        if not self._low():
            self._full = False
            self._say("loop: the worker's disk has room again")
            return None
        self._stopped()
        if self._told is None or now - self._told >= TELL_AGAIN:
            self._told = now
            self._tell(run, DISK_REASON, now)
        return Hold(DISK_REASON, now + RECHECK)

    @synchronized
    def tick(self) -> None:
        """Between cycles: tell the episode in force whether the disk has room."""
        if self._episode is None or self._episode.began() is None:
            return
        if self._low():
            self._episode.low()
        else:
            self._episode.room()

    def _stopped(self) -> None:
        if self._episode is not None:
            self._episode.short()

    def _tell(self, run: RunRecord, reason: str, now: datetime) -> None:
        self._say(f"loop: {reason}")
        try:
            self._notifier.notify(Notice(run.run_id, "", reason, 1, now))
        except Exception as error:
            self._say(f"loop: the notice was not delivered ({type(error).__name__})")

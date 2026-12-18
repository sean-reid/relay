"""How many slots the worker may fill now: `max_concurrent` less what provider rate limits took."""

import threading
import time
from collections.abc import Callable

__all__ = ["BURST", "CLIMB_AFTER", "SlotCeiling"]

CLIMB_AFTER = 300.0
BURST = 120.0


class SlotCeiling:
    """The ceiling on concurrent slots. A rate limit lowers it by one, never below one; each
    `CLIMB_AFTER` seconds since the last rate limit raises it by one, never above `limit`. Rate
    limits within `BURST` seconds of a drop, the longest a request waits one out, belong to the
    same burst: they lower nothing but still restart the climb. It lives in memory, so a
    restarted loop starts at `limit`."""

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._clock = clock
        self._lock = threading.Lock()
        self._level = limit
        self._since = clock()
        self._dropped: float | None = None

    def limited(self) -> None:
        """The provider rate-limited a request."""
        with self._lock:
            self._settle()
            now = self._clock()
            if self._dropped is None or now - self._dropped >= BURST:
                self._level = max(self._level - 1, 1)
                self._dropped = now
            self._since = now

    @property
    def value(self) -> int:
        with self._lock:
            self._settle()
            return self._level

    def _settle(self) -> None:
        now = self._clock()
        steps = int((now - self._since) // CLIMB_AFTER)
        if steps > 0:
            self._level = min(self._level + steps, self._limit)
            self._since += steps * CLIMB_AFTER

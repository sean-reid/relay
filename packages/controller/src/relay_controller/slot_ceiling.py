"""How many slots the worker may fill now: `max_concurrent` less what provider rate limits took."""

import threading
import time
from collections.abc import Callable

__all__ = ["CLIMB_AFTER", "SlotCeiling"]

CLIMB_AFTER = 300.0


class SlotCeiling:
    """The ceiling on concurrent slots. A rate limit lowers it by one, never below one; each
    `CLIMB_AFTER` seconds without another raises it by one, never above `limit`. It lives in
    memory, so a restarted loop starts at `limit`."""

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._clock = clock
        self._lock = threading.Lock()
        self._level = limit
        self._since = clock()

    def limited(self) -> None:
        """The provider rate-limited a request."""
        with self._lock:
            self._settle()
            self._level = max(self._level - 1, 1)
            self._since = self._clock()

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

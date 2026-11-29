"""One request at a time, and a pause between requests that create content."""

import threading
import time
from collections.abc import Callable

MIN_MUTATION_INTERVAL_SECONDS = 1.0
MUTATING = frozenset({"POST", "PATCH", "PUT", "DELETE"})


class Pacer:
    """Holds the session's lock and spaces mutating requests by a monotonic-clock interval."""

    def __init__(
        self,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        interval: float = MIN_MUTATION_INTERVAL_SECONDS,
    ) -> None:
        self.lock = threading.RLock()
        self._sleep = sleep
        self._monotonic = monotonic
        self._interval = interval
        self._last: float | None = None

    def before(self, method: str) -> None:
        """Wait out the interval since the last mutating request; the caller holds the lock."""
        if method.upper() in MUTATING and self._last is not None:
            wait = self._last + self._interval - self._monotonic()
            if wait > 0:
                self._sleep(wait)

    def after(self, method: str) -> None:
        if method.upper() in MUTATING:
            self._last = self._monotonic()

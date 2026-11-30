"""A loop's hold on the store lock: taken at its start, renewed while it runs, given up at its end.

The lock lasts `TTL` and is renewed every `RENEW_SECONDS` by a daemon thread that touches only
the lock record, so it survives an attempt that blocks the loop for hours. The loop also asks
`check` before every step, which renews when a renewal is due by the loop's own clock. A
renewal that fails because the store is away is tried again after `RETRY_SECONDS`, and each
kind of failure is warned about once, from the loop's own thread. When the lock is
found taken over, or has expired without a confirmed renewal, `check` says so once, sets the
stop flag, and answers true from then on: nothing new starts, and the caller exits with `status`.
"""

import contextlib
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

from relay_store.errors import LoopLockHeldError, LoopLockLostError
from relay_store.loop_lock import Held, LoopLock, new_holder

TTL = timedelta(minutes=5)
RENEW_SECONDS = 60.0
RETRY_SECONDS = 15.0
TAKEN_OVER = 4
EXPIRED = 5
JOIN_SECONDS = 5.0


def when(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def refusal(error: LoopLockHeldError) -> str:
    return f"another loop is already working this store: {error.host}, started {when(error.started_at)}"


class LoopLockHold:
    def __init__(
        self,
        lock: LoopLock,
        held: Held,
        clock: Callable[[], datetime],
        stopped: threading.Event,
        warn: Callable[[str], None],
        notify: Callable[[str, datetime], None],
        every: float,
    ) -> None:
        self._lock = lock
        self._held = held
        self._renewed_at = held.written_at
        self._clock = clock
        self._stopped = stopped
        self._warn = warn
        self._notify = notify
        self._every = every
        self._retry = timedelta(seconds=min(RETRY_SECONDS, every))
        self._failed_at: datetime | None = None
        self._unreported: list[str] = []
        self._reported: set[str] = set()
        self._guard = threading.Lock()
        self._done = threading.Event()
        self._lost = False
        self._status: int | None = None
        self._thread = threading.Thread(target=self._beat, name="loop-lock", daemon=True)

    @property
    def status(self) -> int | None:
        """The exit status the lock calls for once `check` has said to stop, else None."""
        return self._status

    def check(self, now: datetime) -> bool:
        """Whether no new step may start: the lock was taken over, or cannot be known to be held.

        Renews first when the last renewal is older than the beat. Reports once.
        """
        if self._status is None and not self._lost and self._due(now):
            self._renew(now)
        self._report()
        held = self._held
        if self._lost:
            return self._stop(
                TAKEN_OVER,
                f"the store lock held by {held.holder.host} since {when(held.holder.started_at)} "
                "was taken over by another loop, so no new step starts",
                now,
            )
        if now >= held.expires_at:
            return self._stop(
                EXPIRED,
                f"the store lock held by {held.holder.host} was not renewed before it expired "
                f"at {when(held.expires_at)}, so no new step starts",
                now,
            )
        return self._status is not None

    def _due(self, now: datetime) -> bool:
        with self._guard:
            if self._failed_at is not None and now < self._failed_at + self._retry:
                return False
            return now >= self._renewed_at + timedelta(seconds=self._every)

    def _report(self) -> None:
        with self._guard:
            kinds, self._unreported = self._unreported, []
        for kind in kinds:
            self._warn(f"loop: renewing the store lock failed ({kind}); it is tried again")

    def _stop(self, status: int, sentence: str, now: datetime) -> bool:
        self._stopped.set()
        if self._status is None:
            self._status = status
            self._warn(f"loop: {sentence}")
            self._notify(sentence, now)
        return True

    def _renew(self, now: datetime) -> None:
        with self._guard:
            held = self._held
        try:
            renewed = self._lock.renew(held, now, TTL)
        except LoopLockLostError:
            self._lost = True
            self._stopped.set()
            return
        except Exception as error:
            with self._guard:
                self._failed_at = now
                kind = type(error).__name__
                if kind not in self._reported:
                    self._reported.add(kind)
                    self._unreported.append(kind)
            return
        with self._guard:
            self._failed_at = None
            if renewed.version >= self._held.version:
                self._held = renewed
                self._renewed_at = now

    def _beat(self) -> None:
        while not self._done.wait(self._every):
            if self._lost:
                return
            self._renew(self._clock())

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._done.set()
        self._thread.join(JOIN_SECONDS)
        try:
            self._lock.release(self._held)
        except Exception as error:
            self._warn(
                f"loop: the store lock was not released ({type(error).__name__}); "
                f"it expires at {when(self._held.expires_at)}"
            )


@contextlib.contextmanager
def holding(
    lock: LoopLock,
    clock: Callable[[], datetime],
    stopped: threading.Event,
    warn: Callable[[str], None],
    notify: Callable[[str, datetime], None],
    refuse: Callable[[str], Exception],
    every: float | None = None,
    exclusive: bool = False,
) -> Iterator[LoopLockHold]:
    """Take the store lock as a new holder, or raise `refuse(sentence)` when another loop holds
    it. Renews it until the block ends, then gives it up. `exclusive` is the caller's proof that
    no other loop process is alive on this store's scratch directory."""
    start = clock()
    try:
        held = lock.take(new_holder(start), start, TTL, exclusive)
    except LoopLockHeldError as error:
        raise refuse(refusal(error)) from None
    hold = LoopLockHold(
        lock, held, clock, stopped, warn, notify, RENEW_SECONDS if every is None else every
    )
    hold.start()
    try:
        yield hold
    finally:
        hold.close()

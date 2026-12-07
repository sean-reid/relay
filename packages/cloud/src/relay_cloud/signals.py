"""A closed terminal or a SIGTERM ends the run: it raises Terminated where the code is, unless
a tofu step is running, which holds the signal back until it is safe."""

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from relay_cloud.errors import Terminated

STOPPING = (signal.SIGHUP, signal.SIGTERM)


def _raise(number: int, _frame: Any) -> None:
    raise Terminated(number)


@contextmanager
def ending_on_hangup() -> Iterator[None]:
    previous: dict[signal.Signals, Any] = {}
    try:
        for number in STOPPING:
            previous[number] = signal.signal(number, _raise)
    except ValueError:
        previous.clear()
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


HELD = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Held:
    """Holds SIGINT, SIGTERM and SIGHUP until the block ends, so a short pair of writes is
    finished and not cut between them. `reraise` then raises the first one that arrived, marked as
    reported; the others are ignored. The signals are masked while the handlers are swapped, so
    none arrives with the wrong handler in place."""

    def __init__(self) -> None:
        self.signum: int | None = None
        self._previous: dict[signal.Signals, Any] = {}

    def _note(self, number: int, _frame: Any) -> None:
        if self.signum is None:
            self.signum = number

    def __enter__(self) -> "Held":
        before = signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
        try:
            for number in HELD:
                self._previous[number] = signal.signal(number, self._note)
        except ValueError:
            self._restore()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, before)
        return self

    def _restore(self) -> None:
        for number, handler in self._previous.items():
            signal.signal(number, handler)
        self._previous.clear()

    def __exit__(self, *_: object) -> None:
        before = signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, HELD)
            signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
            self._restore()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, before)

    def reraise(self) -> None:
        if self.signum is None:
            return
        error: BaseException = (
            KeyboardInterrupt() if self.signum == signal.SIGINT else Terminated(self.signum)
        )
        error.__dict__["reported"] = True
        raise error

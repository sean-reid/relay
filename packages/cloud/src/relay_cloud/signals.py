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


class Held:
    """Holds SIGINT and SIGTERM until the block ends, so a short pair of writes is finished and
    not cut between them. `reraise` then raises the one that arrived, marked as reported."""

    def __init__(self) -> None:
        self.signum: int | None = None
        self._previous: dict[signal.Signals, Any] = {}

    def _note(self, number: int, _frame: Any) -> None:
        if self.signum is None:
            self.signum = number

    def __enter__(self) -> "Held":
        try:
            for number in (signal.SIGINT, signal.SIGTERM):
                self._previous[number] = signal.signal(number, self._note)
        except ValueError:
            self._previous.clear()
        return self

    def __exit__(self, *_: object) -> None:
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    def reraise(self) -> None:
        if self.signum is None:
            return
        error: BaseException = (
            KeyboardInterrupt() if self.signum == signal.SIGINT else Terminated(self.signum)
        )
        error.reported = True  # type: ignore[attr-defined]
        raise error

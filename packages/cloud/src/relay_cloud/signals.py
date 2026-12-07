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

"""Tells a caller where a sandbox put its copy of the tree, for as long as the copy is there."""

import contextlib
import contextvars
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

Receive = Callable[[Path | None, Sequence[str]], None]

_receive: contextvars.ContextVar[Receive | None] = contextvars.ContextVar("work_copy", default=None)


@contextlib.contextmanager
def telling(receive: Receive) -> Iterator[None]:
    """Sandboxes run by this thread inside the block call `receive` with their copy and the
    paths they discard from it, and with None when the copy is about to go."""
    token = _receive.set(receive)
    try:
        yield
    finally:
        _receive.reset(token)


def show(copy: Path | None, discard: Sequence[str] = ()) -> None:
    receive = _receive.get()
    if receive is not None:
        receive(copy, discard)

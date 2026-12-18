"""Ending the attempt in progress when the owner cancels its run."""

import contextlib
import threading
from collections.abc import Callable, Iterator

POLL_SECONDS = 2.0


@contextlib.contextmanager
def ending_on_cancel(
    cancelled: Callable[[], bool],
    remove: Callable[[], object],
    every: float | None = None,
) -> Iterator[None]:
    """Ask `cancelled` every `every` seconds while the block runs; once it is true, call `remove`
    every `every` seconds until the block ends.

    `remove` takes away the attempt's containers, which returns its sandbox call. It is repeated
    because a container still being created when it first runs is not found. A failure of either
    callable is retried at the next tick.
    """
    every = POLL_SECONDS if every is None else every
    done = threading.Event()

    def watch() -> None:
        asked = False
        while not done.wait(every):
            with contextlib.suppress(Exception):
                asked = asked or cancelled()
                if asked:
                    remove()

    thread = threading.Thread(target=watch, name="cancel-watch", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(every + 5)

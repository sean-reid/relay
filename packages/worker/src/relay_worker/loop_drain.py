"""Ending the attempt in progress when a stop has waited long enough."""

import contextlib
import threading
from collections.abc import Callable, Iterator

from relay_controller.orphans import Swept

DRAIN_SECONDS = 240.0
CLOSE_SECONDS = 300.0
REMOVE_EVERY = 2.0
JOIN_SECONDS = 5.0


@contextlib.contextmanager
def draining(
    stopped: threading.Event,
    window: float,
    remove: Callable[[], Swept],
    warn: Callable[[str], None],
    cut: threading.Event,
    every: float = REMOVE_EVERY,
) -> Iterator[None]:
    """Once `stopped` is set and `window` seconds pass before the block ends, set `cut` and remove
    this instance's containers, again every `every` seconds, until the block ends.

    Removing the containers returns the sandbox call of the attempt in progress, and `cut` tells
    the worker to end that attempt as held by the host. The window is shorter than the unit's stop
    timeout, so the loop closes its evidence and exits before systemd kills it.
    """
    done = threading.Event()

    def watch() -> None:
        while not stopped.wait(0.5):
            if done.is_set():
                return
        if done.wait(window):
            return
        warn(
            f"the attempt did not finish within {window:g} seconds of the stop, so its "
            "containers are removed and it is set aside"
        )
        cut.set()
        said = ""
        while True:
            try:
                remove()
            except Exception as error:
                if (now := f"{type(error).__name__}: {error}") != said:
                    warn(f"removing the containers failed, trying again: {now}")
                    said = now
            if done.wait(every):
                return

    thread = threading.Thread(target=watch, name="drain", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(JOIN_SECONDS)

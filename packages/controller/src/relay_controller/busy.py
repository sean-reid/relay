"""One controller per run: the lock that keeps a second one out, and the refusal it gets."""

import contextlib
import fcntl
from collections.abc import Iterator
from pathlib import Path

from relay_controller.session import ControllerError


class RunBusyError(ControllerError):
    pass


@contextlib.contextmanager
def exclusive(path: Path, run_id: str) -> Iterator[None]:
    """A second controller fails at once instead of waiting."""
    with path.open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunBusyError(f"run {run_id} is already being carried") from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)

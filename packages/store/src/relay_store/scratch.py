"""Where a machine keeps what it can rebuild: run directories, git workspaces, and locks.

Under the root:

    runs/<run id>/   evidence, check logs, and the controller lock; with the file store this
                     directory also holds the run's records
    work/<run id>/   the controller's git repository and working trees for the run; the loop
                     removes it once the run is over
    worker.lock      held by the one relay-worker invocation working this root
    loop.lock        held by the one controller loop working this root
"""

import contextlib
import fcntl
from collections.abc import Iterator
from pathlib import Path

from relay_store import journal


@contextlib.contextmanager
def run_lock(directory: Path, name: str = "lock") -> Iterator[None]:
    """Hold the lock file `name` in `directory`, the run's record lock by default, for the block."""
    with (directory / name).open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


class Scratch:
    """Paths under one root. `journaled` is true when the records are files in `runs/`.

    The directories are not made until something needs them; a file store's run directory
    exists from the moment the run is submitted.
    """

    def __init__(self, root: Path, *, journaled: bool = False) -> None:
        self.root = root
        self.journaled = journaled

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    def run_directory(self, run_id: str) -> Path:
        return self.runs / run_id

    def workspace(self, run_id: str) -> Path:
        return self.root / "work" / run_id

    def controller_lock(self, run_id: str) -> Path:
        """The lock excludes controllers on this machine only."""
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "controller.lock"

    def worker_lock(self) -> Path:
        """The lock excludes workers on this machine only."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / "worker.lock"

    def loop_lock(self) -> Path:
        """The lock excludes controller loops on this machine only."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / "loop.lock"

    def recover(self, run_id: str) -> None:
        """Finish any move an interrupted controller left half written in the file journal."""
        if not self.journaled:
            return
        directory = self.run_directory(run_id)
        with run_lock(directory):
            journal.recover(directory)

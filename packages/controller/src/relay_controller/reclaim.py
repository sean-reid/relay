"""Deleting the git workspace of a run that is over."""

import shutil
from collections.abc import Callable, Collection
from pathlib import Path

from relay_controller.busy import RunBusyError, exclusive
from relay_controller.sandbox_tree import open_up
from relay_domain.runs import RunRecord
from relay_domain.states import is_terminal
from relay_store.scratch import Scratch

__all__ = ["PER_CYCLE", "Reclaimer"]

PER_CYCLE = 3


def _remove(path: Path) -> None:
    """Delete `path` without following a link: a link is unlinked, never entered."""
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return
    try:
        shutil.rmtree(path)
    except PermissionError:
        open_up(path)
        shutil.rmtree(path)


def _problem(error: OSError, path: Path) -> str:
    return f"{error.filename or path}: errno {error.errno}, {error.strerror}"


class Reclaimer:
    """Deletes the workspaces of runs in a final state, a few each cycle.

    Only entries of the workspaces directory named for a final run are touched, so a live run, a
    run whose record does not load, and anything else under the root stay. A run a controller
    holds is skipped. A deletion that fails is reported once and tried again next cycle; no
    problem here ever raises.
    """

    def __init__(self, say: Callable[[str], None], limit: int = PER_CYCLE) -> None:
        self._say = say
        self._limit = limit
        self._reported: dict[str, str] = {}

    def sweep(self, scratch: Scratch, runs: Collection[RunRecord]) -> int:
        """Delete up to the limit of workspaces and return how many went."""
        try:
            return self._sweep(scratch, runs)
        except OSError as error:
            self._report("work", _problem(error, scratch.root / "work"))
            return 0

    def _sweep(self, scratch: Scratch, runs: Collection[RunRecord]) -> int:
        top = scratch.root / "work"
        if not top.is_dir():
            return 0
        ended = {run.run_id for run in runs if is_terminal(run.state)}
        removed = attempted = 0
        for entry in sorted(top.iterdir()):
            if entry.name not in ended:
                continue
            if attempted >= self._limit:
                break
            attempted += 1
            try:
                with exclusive(scratch.controller_lock(entry.name), entry.name):
                    _remove(entry)
            except RunBusyError:
                continue
            except OSError as error:
                self._report(entry.name, _problem(error, entry))
                continue
            self._reported.pop(entry.name, None)
            removed += 1
        return removed

    def _report(self, key: str, problem: str) -> None:
        if self._reported.get(key) != problem:
            self._reported[key] = problem
            self._say(f"loop: the workspace of {key} was not removed ({problem})")

"""Deleting the git workspace of a run that is over."""

import shutil
from collections.abc import Callable, Collection
from pathlib import Path

from relay_controller.busy import RunBusyError, exclusive
from relay_domain.runs import RunRecord
from relay_domain.states import is_terminal
from relay_store.scratch import Scratch

__all__ = ["reclaim"]


def _remove(path: Path) -> None:
    """Delete `path` without following a link: a link is unlinked, never entered."""
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return
    shutil.rmtree(path)


def reclaim(
    scratch: Scratch,
    runs: Collection[RunRecord],
    say: Callable[[str], None],
) -> int:
    """Delete the workspace of every run in `runs` that is in a final state, and count them.

    Only entries of the workspaces directory named for a final run are touched, so a live run,
    a run whose record does not load, and anything else under the root stay. A run a controller
    holds is skipped, and a deletion that fails is reported and left for the next call.
    """
    top = scratch.root / "work"
    if not top.is_dir():
        return 0
    ended = {run.run_id for run in runs if is_terminal(run.state)}
    removed = 0
    for entry in sorted(top.iterdir()):
        if entry.name not in ended:
            continue
        try:
            with exclusive(scratch.controller_lock(entry.name), entry.name):
                _remove(entry)
            removed += 1
        except RunBusyError:
            continue
        except OSError as error:
            say(f"loop: the workspace of {entry.name} was not removed ({type(error).__name__})")
    return removed

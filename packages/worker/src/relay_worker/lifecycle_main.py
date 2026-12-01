"""`relay-worker lifecycle beat`: say in the store that the loop on this machine is alive."""

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.heartbeat import this_host
from relay_controller.lifebeat import beat_of
from relay_controller.watching import Verdict, alive, judge, read
from relay_store.backend import open_backend
from relay_store.errors import LifecycleRaceError


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _now() -> datetime:
    return datetime.now(UTC)


def lifecycle_beat(
    store: Path | None,
    clock: Callable[[], datetime] = _now,
    say: Callable[[str], None] = _say,
    is_alive: Callable[[int], bool] = alive,
) -> int:
    """Write the loop's beat from its heartbeat file when the loop is alive by it; returns 0 when
    it was written or when there is no live loop, and 1 when the store refuses.

    The beat is dated now, so a loop blocked in an attempt keeps beating. A loop that wrote its
    own beat a moment ago leaves this one to it.
    """
    try:
        backend = open_backend(store)
    except Exception as error:
        say(f"the store could not be opened ({type(error).__name__}: {error})")
        return 1
    try:
        heartbeat = read(backend.scratch.root)
    except ValueError as error:
        say(f"no live loop: {error}")
        return 0
    if heartbeat is None:
        say("no live loop: no loop has written a heartbeat here")
        return 0
    now = clock()
    found = judge(heartbeat, now, this_host(), is_alive)
    if found.verdict is not Verdict.RUNNING:
        say(f"no live loop: {found}")
        return 0
    try:
        backend.lifecycle.beat(beat_of(heartbeat, now))
    except LifecycleRaceError:
        say("the loop's own beat was written meanwhile")
        return 0
    except Exception as error:
        say(f"the store refused the beat ({type(error).__name__})")
        return 1
    return 0

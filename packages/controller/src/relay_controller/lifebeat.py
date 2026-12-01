"""The loop's beat in the store's lifecycle record, from the heartbeat the loop writes."""

import re
from collections.abc import Callable
from datetime import datetime, timedelta

from relay_controller.heartbeat import HOLD, Heartbeat
from relay_domain.lifecycle import Beat
from relay_store.lifecycle import LifecycleRecords

EVERY = timedelta(seconds=60)
UNSAFE_HOST = re.compile(r"[^A-Za-z0-9_-]")


def beat_of(heartbeat: Heartbeat, at: datetime) -> Beat:
    """The lifecycle beat that says the loop `heartbeat` describes is alive at `at`."""
    return Beat(
        at=at,
        host=UNSAFE_HOST.sub("-", heartbeat.host)[:63] or "unknown",
        started_at=heartbeat.started_at or heartbeat.at,
        cycle=heartbeat.cycle,
        boot=heartbeat.boot,
        step=heartbeat.step,
    )


class LifeBeats:
    """Writes a beat for each heartbeat the loop writes, from the loop's own thread.

    A beat is written at each step and at the end of each cycle, and while the loop sleeps or asks a
    hook about a run at most once every `EVERY`. A heartbeat marked stopped is not a beat. A write that fails never reaches
    the loop; each kind of failure is told to `say` once.
    """

    def __init__(
        self,
        lifecycle: LifecycleRecords,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
    ) -> None:
        self._lifecycle = lifecycle
        self._clock = clock
        self._say = say
        self._last: datetime | None = None
        self._told: set[str] = set()

    def __call__(self, heartbeat: Heartbeat) -> None:
        if heartbeat.stopped:
            return
        now = self._clock()
        slow = heartbeat.sleeping_until is not None or heartbeat.step == HOLD
        if slow and self._last is not None and now - self._last < EVERY:
            return
        self._last = now
        try:
            self._lifecycle.beat(beat_of(heartbeat, now))
        except Exception as error:
            kind = type(error).__name__
            if kind not in self._told:
                self._told.add(kind)
                self._say(f"loop: the lifecycle beat was not written ({kind}); the loop goes on")

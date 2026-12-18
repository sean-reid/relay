"""The loop's beat in the store's lifecycle record, from the heartbeat the loop writes."""

import os
import re
from collections.abc import Callable
from datetime import datetime, timedelta

from relay_controller.heartbeat import HOLD, Heartbeat
from relay_domain.lifecycle import HOST_PATTERN, Beat, Stopped
from relay_store.lifecycle import LifecycleRecords
from relay_store.loop_lock import MACHINE_VARIABLE

EVERY = timedelta(seconds=60)
UNSAFE_HOST = re.compile(r"[^A-Za-z0-9_-]")


def beat_host(heartbeat: Heartbeat) -> str:
    """The host id the host files name in the environment, else the heartbeat's host name."""
    named = os.environ.get(MACHINE_VARIABLE, "")
    if re.fullmatch(HOST_PATTERN, named):
        return named
    return UNSAFE_HOST.sub("-", heartbeat.host)[:63] or "unknown"


def beat_of(
    heartbeat: Heartbeat, at: datetime, stopped: Stopped | None = None, release: str | None = None
) -> Beat:
    """The lifecycle beat that says the loop `heartbeat` describes is alive at `at`, or with
    `stopped` that it stopped for that reason."""
    return Beat(
        at=at,
        host=beat_host(heartbeat),
        started_at=heartbeat.started_at or heartbeat.at,
        cycle=heartbeat.cycle,
        boot=heartbeat.boot,
        step=heartbeat.step,
        stopped=stopped,
        release=release,
    )


class LifeBeats:
    """Writes a beat for each heartbeat the loop writes, from the loop's own thread.

    A beat is written at each start-up phase, each step, and at the end of each cycle, and while
    the loop sleeps or asks a hook about a run at most once every `EVERY`. A heartbeat marked
    stopped is not a beat, but the one marked idle is kept for `stopped`, which writes the beat
    that says the loop stopped for want of work. A write that fails never reaches the loop;
    each kind of failure is told to `say` once. Each beat names `release`, the release the loop runs.
    """

    def __init__(
        self,
        lifecycle: LifecycleRecords,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        release: str | None = None,
    ) -> None:
        self._release = release
        self._lifecycle = lifecycle
        self._clock = clock
        self._say = say
        self._last: datetime | None = None
        self._idle: Heartbeat | None = None
        self._told: set[str] = set()

    def __call__(self, heartbeat: Heartbeat) -> None:
        if heartbeat.stopped:
            self._idle = heartbeat if heartbeat.idle else None
            return
        now = self._clock()
        slow = heartbeat.sleeping_until is not None or heartbeat.step == HOLD
        if slow and self._last is not None and now - self._last < EVERY:
            return
        self._last = now
        self._write(beat_of(heartbeat, now, release=self._release))

    def stopped(self) -> None:
        """Write the beat that says the loop stopped idle, from the heartbeat marked so."""
        if self._idle is not None:
            self._write(beat_of(self._idle, self._clock(), Stopped.IDLE, self._release))

    def _write(self, beat: Beat) -> None:
        try:
            self._lifecycle.beat(beat)
        except Exception as error:
            kind = type(error).__name__
            if kind not in self._told:
                self._told.add(kind)
                self._say(f"loop: the lifecycle beat was not written ({kind}); the loop goes on")

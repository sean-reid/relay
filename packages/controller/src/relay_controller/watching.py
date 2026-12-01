"""Telling the owner's phone that the controller loop has stopped, from its heartbeat file alone."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from pydantic import ValidationError

from relay_controller.channels import Channel
from relay_controller.heartbeat import Heartbeat, short_host, this_host
from relay_controller.loop_state import HEARTBEAT
from relay_controller.messages import Kind, compose, loop_key
from relay_controller.notices import Notice
from relay_controller.sending import Sender
from relay_store.outbox import OutboxRecords

SLEEP_FACTOR = 2
FUTURE = timedelta(minutes=5)
REMEMBERED = timedelta(hours=48)


class Verdict(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    STOPPED_ON_REQUEST = "stopped on request"
    STOPPED_IDLE = "stopped idle"
    NEVER_STARTED = "never started"
    UNREADABLE = "unreadable"
    DEFERRED = "waiting one more interval, the watcher has just started"


@dataclass(frozen=True)
class Finding:
    verdict: Verdict
    why: str = ""
    by_age: bool = False

    def __str__(self) -> str:
        return f"loop {self.verdict.value}" + (f": {self.why}" if self.why else "")


def alive(pid: int) -> bool:
    """Whether a process with this id may exist: only "no such process" says it does not."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True
    return True


def read(root: Path) -> Heartbeat | None:
    """The heartbeat under `root`, none when there is no file, `ValueError` when it is no heartbeat."""
    try:
        text = (root / HEARTBEAT).read_text("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"the heartbeat cannot be read ({type(error).__name__})") from None
    try:
        return Heartbeat.model_validate_json(text)
    except ValidationError:
        raise ValueError("the heartbeat file is not a heartbeat") from None


def judge(
    beat: Heartbeat,
    now: datetime,
    host: str,
    is_alive: Callable[[int], bool] = alive,
    slept: float = 0.0,
) -> Finding:
    """Stopped when its process is gone from this machine, or its age less `slept` seconds the
    machine spent asleep passes its own limit. A heartbeat marked as stopped was asked to, or
    had no work."""
    if beat.stopped:
        return Finding(Verdict.STOPPED_IDLE if beat.idle else Verdict.STOPPED_ON_REQUEST)
    if short_host(beat.host) == host and not is_alive(beat.pid):
        return Finding(Verdict.STOPPED, "its process is gone")
    if (now - beat.at).total_seconds() - slept > beat.limit_seconds:
        return Finding(Verdict.STOPPED, "silent past its own limit", by_age=True)
    return Finding(Verdict.RUNNING)


class _Quiet:
    def __init__(self, say: Callable[[str], None]) -> None:
        self._say = say

    def notify(self, notice: Notice) -> None:
        self._say(f"watch: {notice.reason}")


class Watcher:
    """One pass at a time over the heartbeat under `root`; it takes no lock and writes only the outbox.

    A stopped loop is announced once, keyed by its last heartbeat, through the loop's own sender.
    When the wall clock ran more than `SLEEP_FACTOR` intervals ahead of the monotonic one between
    passes, the machine slept and the loop with it; that time is not counted against a heartbeat
    written before it. With `settle`, a watcher with no history holds its first verdict that a
    heartbeat is too old for one interval, since it cannot know whether the machine just woke.
    """

    def __init__(
        self,
        root: Path,
        outbox: OutboxRecords,
        channel: Channel | None,
        *,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
        interval: float,
        say: Callable[[str], None],
        host: str | None = None,
        is_alive: Callable[[int], bool] = alive,
        settle: bool = True,
    ) -> None:
        self._root = root
        self._clock = clock
        self._monotonic = monotonic
        self._interval = interval
        self._say = say
        self._host = short_host(host) if host else this_host()
        self._alive = is_alive
        self._settle = settle
        self._sender = None if channel is None else Sender(outbox, channel, _Quiet(say), clock, say)
        self._last: tuple[datetime, float] | None = None
        self._settled_at: float | None = None
        self._sleeps: list[tuple[datetime, float]] = []

    def check(self) -> Finding:
        """Judge the heartbeat now, and announce a loop that has stopped."""
        now = self._clock()
        mono = self._monotonic()
        self._note_sleep(now, mono)
        try:
            beat = read(self._root)
        except ValueError as error:
            return Finding(Verdict.UNREADABLE, str(error))
        if beat is None:
            return Finding(Verdict.NEVER_STARTED)
        if beat.at > now + FUTURE:
            return Finding(Verdict.UNREADABLE, "the heartbeat is dated in the future")
        slept = sum(length for ended, length in self._sleeps if ended > beat.at)
        found = judge(beat, now, self._host, self._alive, slept)
        if found.verdict is not Verdict.STOPPED:
            return found
        if found.by_age and self._settling(mono):
            return Finding(Verdict.DEFERRED)
        self._announce(beat, now)
        return found

    def _settling(self, mono: float) -> bool:
        return self._settle and self._settled_at is not None and mono < self._settled_at

    def _note_sleep(self, now: datetime, mono: float) -> None:
        if self._last is None:
            self._settled_at = mono + self._interval
        else:
            excess = (now - self._last[0]).total_seconds() - (mono - self._last[1])
            if excess > SLEEP_FACTOR * self._interval:
                self._sleeps.append((now, excess))
        self._last = (now, mono)
        self._sleeps = [(end, length) for end, length in self._sleeps if now - end < REMEMBERED]

    def _announce(self, beat: Heartbeat, now: datetime) -> None:
        if self._sender is not None:
            self._sender.send([compose(Kind.LOOP_STOPPED, loop_key(beat.at), at=now)])

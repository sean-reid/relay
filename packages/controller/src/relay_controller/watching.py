"""Telling the owner's phone that the controller loop has stopped, from its heartbeat file alone."""

import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import ValidationError

from relay_controller.channels import Channel
from relay_controller.heartbeat import Heartbeat
from relay_controller.loop_state import HEARTBEAT
from relay_controller.messages import Kind, compose, loop_key
from relay_controller.notices import Notice
from relay_controller.sending import Sender
from relay_store.outbox import OutboxRecords

SLEEP_FACTOR = 2


class Verdict(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    NEVER_STARTED = "never started"
    UNREADABLE = "unreadable"
    DEFERRED = "waiting one more interval, the machine was asleep"


@dataclass(frozen=True)
class Finding:
    verdict: Verdict
    why: str = ""

    def __str__(self) -> str:
        return f"loop {self.verdict.value}" + (f": {self.why}" if self.why else "")


def alive(pid: int) -> bool:
    """Whether a process with this id exists on this machine."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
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
    beat: Heartbeat, now: datetime, host: str, is_alive: Callable[[int], bool] = alive
) -> Finding:
    """Stopped when its process is gone from this machine, or it is older than its own limit."""
    if beat.host == host and not is_alive(beat.pid):
        return Finding(Verdict.STOPPED, "its process is gone")
    if (now - beat.at).total_seconds() > beat.limit_seconds:
        return Finding(Verdict.STOPPED, "silent past its own limit")
    return Finding(Verdict.RUNNING)


class _Quiet:
    def __init__(self, say: Callable[[str], None]) -> None:
        self._say = say

    def notify(self, notice: Notice) -> None:
        self._say(f"watch: {notice.reason}")


class Watcher:
    """One pass at a time over the heartbeat under `root`; it takes no lock and writes only the outbox.

    A stopped loop is announced once, keyed by its last heartbeat, through the loop's own sender.
    When the wall clock ran more than `SLEEP_FACTOR` intervals ahead of the monotonic one since
    the last pass, the machine slept and the loop with it, so a stopped verdict waits one
    interval.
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
    ) -> None:
        self._root = root
        self._clock = clock
        self._monotonic = monotonic
        self._interval = interval
        self._say = say
        self._host = host or socket.gethostname()
        self._alive = is_alive
        self._sender = None if channel is None else Sender(outbox, channel, _Quiet(say), clock, say)
        self._last: tuple[datetime, float] | None = None
        self._hold_until = 0.0

    def check(self) -> Finding:
        """Judge the heartbeat now, and announce a loop that has stopped."""
        self._sleep_check()
        try:
            beat = read(self._root)
        except ValueError as error:
            return Finding(Verdict.UNREADABLE, str(error))
        if beat is None:
            return Finding(Verdict.NEVER_STARTED)
        found = judge(beat, self._clock(), self._host, self._alive)
        if found.verdict is not Verdict.STOPPED:
            return found
        if self._monotonic() < self._hold_until:
            return Finding(Verdict.DEFERRED)
        self._announce(beat)
        return found

    def _sleep_check(self) -> None:
        wall, mono = self._clock(), self._monotonic()
        if self._last is not None:
            behind = (wall - self._last[0]).total_seconds() - (mono - self._last[1])
            if behind > SLEEP_FACTOR * self._interval:
                self._hold_until = mono + self._interval
        self._last = (wall, mono)

    def _announce(self, beat: Heartbeat) -> None:
        if self._sender is None:
            return
        now = self._clock()
        self._sender.send([compose(Kind.LOOP_STOPPED, loop_key(beat.at), at=now)])

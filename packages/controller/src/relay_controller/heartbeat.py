"""The loop's heartbeat file: what it is doing, and how long that may take before it is hung."""

import json
import math
import os
import re
import socket
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from relay_controller.heartbeat_limits import (
    BETWEEN_LIMIT,
    CONTROL_LIMIT,
    HOLD_LIMIT,
    IDLE_MARGIN,
    MAX_LIMIT,
    PUBLISH_LIMIT,
    REQUEST_LIMIT,
    START_LIMIT,
    UNREAD_ATTEMPT,
    UNREAD_VERIFICATION,
)
from relay_controller.loop_state import HEARTBEAT, STARTING, write_atomically
from relay_controller.loop_steps import Step
from relay_domain.events import UtcDatetime
from relay_domain.lifecycle import HOST_PATTERN
from relay_domain.running_slots import SLOT_LIMIT, WAIT_LIMIT, RunningSlot, SlotWait
from relay_store.loop_lock import BOOT_VARIABLE

HOLD = "hold"
MAX_PID = 2**31
STEP_LIMITS = {
    Step.CONTROL: CONTROL_LIMIT,
    Step.REQUEST: REQUEST_LIMIT,
    Step.PUBLISH: PUBLISH_LIMIT,
}


def step_limit(step: Step, carry: Callable[[], float]) -> float:
    """How long `step` may take; `carry` says so for a carry, and a carry it cannot say for is
    given the longest an attempt and its checks can run unread."""
    try:
        return carry() if step is Step.CARRY else STEP_LIMITS[step]
    except Exception:
        return UNREAD_ATTEMPT + UNREAD_VERIFICATION


def short_host(name: str) -> str:
    """A machine's name without its domain and in lower case, so `Name.local` and `name` agree."""
    return name.split(".")[0].lower()


def this_host() -> str:
    return short_host(socket.gethostname()) or "unknown"


def boot_id() -> str | None:
    """The boot the host files name in the environment, when it is a usable id."""
    found = os.environ.get(BOOT_VARIABLE, "")
    return found if re.fullmatch(HOST_PATTERN, found) else None


class Heartbeat(BaseModel):
    """One write of `loop/heartbeat.json`. `limit_seconds` counts from `at`.

    `stopped` is set by a loop that returned because it was asked to, and `idle` beside it by a
    loop that returned because it had no work. `started_at` and `boot` name the loop process.
    """

    model_config = ConfigDict(frozen=True)

    at: UtcDatetime
    pid: int = Field(gt=0, lt=MAX_PID)
    host: str = Field(min_length=1)
    cycle: int = Field(ge=0)
    last: str
    limit_seconds: float = Field(gt=0, le=MAX_LIMIT, allow_inf_nan=False)
    step: str | None = None
    run: str | None = None
    step_started_at: UtcDatetime | None = None
    sleeping_until: UtcDatetime | None = None
    stopped: bool | None = None
    idle: bool | None = None
    started_at: UtcDatetime | None = None
    boot: str | None = None
    resumed: bool | None = None
    slots: tuple[RunningSlot, ...] = Field(default=(), max_length=SLOT_LIMIT)
    waiting: tuple[SlotWait, ...] = Field(default=(), max_length=WAIT_LIMIT)


class Beacon:
    """Writes the heartbeat. A write that fails is told to `say` and never raises.

    `observer` is told each heartbeat after it is on disk; what it raises is told to `say`.
    """

    def __init__(
        self,
        root: Path,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        pid: int,
        host: str | None = None,
        started_at: datetime | None = None,
        boot: str | None = None,
        resumed: bool = False,
        observer: Callable[[Heartbeat], None] | None = None,
        running: Callable[[], tuple[RunningSlot, ...]] | None = None,
        waiting: Callable[[], tuple[SlotWait, ...]] | None = None,
    ) -> None:
        self._running = running
        self._waiting = waiting
        self._path = root / HEARTBEAT
        self._started_at = started_at
        self._boot = boot
        self._resumed = resumed
        self._observer = observer
        self._clock = clock
        self._say = say
        self._pid = pid
        self._host = short_host(host) if host else this_host()

    def step(
        self, cycle: int, last: str, step: Step, run_id: str, carry: Callable[[], float]
    ) -> None:
        """Before `step` on a run; `carry` says how long a carry may take."""
        self._write(self._clock(), cycle, last, step_limit(step, carry), step.value, run_id)

    def hold(self, cycle: int, last: str, run_id: str) -> None:
        """Before the caller's hook is asked about a run; it may build an image."""
        self._write(self._clock(), cycle, last, HOLD_LIMIT, HOLD, run_id)

    def starting(self, phase: str, limit: float = START_LIMIT) -> None:
        """Before a start-up phase, which may take `limit`; the loop has no cycle yet. A beacon
        made `resumed` marks every start-up heartbeat as written over a loop that ran before."""
        self._write(self._clock(), 0, f"starting: {phase}", limit, STARTING)

    def between(self, cycle: int, last: str) -> None:
        """After a cycle's work, before the next step."""
        self._write(self._clock(), cycle, last, BETWEEN_LIMIT)

    def idle(self, cycle: int, last: str, seconds: float) -> None:
        """Before sleeping `seconds`; the loop is presumed hung `IDLE_MARGIN` after it should wake."""
        now = self._clock()
        until = now + timedelta(seconds=seconds)
        self._write(now, cycle, last, seconds + IDLE_MARGIN, sleeping_until=until)

    def stopped(self, cycle: int, last: str, idle: bool = False) -> None:
        """The loop is returning because it was asked to, or with `idle` because it had no work,
        not because it died."""
        self._write(self._clock(), cycle, last, BETWEEN_LIMIT, stopped=True, idle=idle or None)

    def _slots(self) -> tuple[RunningSlot, ...]:
        if self._running is None:
            return ()
        try:
            return tuple(sorted(self._running(), key=lambda slot: slot.started_at))[:SLOT_LIMIT]
        except Exception as error:
            self._say(f"loop: the running slots were not listed ({type(error).__name__})")
            return ()

    def _waits(self) -> tuple[SlotWait, ...]:
        if self._waiting is None:
            return ()
        try:
            return self._waiting()[:WAIT_LIMIT]
        except Exception as error:
            self._say(f"loop: the waiting runs were not listed ({type(error).__name__})")
            return ()

    def _write(
        self,
        at: datetime,
        cycle: int,
        last: str,
        limit: float,
        step: str | None = None,
        run: str | None = None,
        sleeping_until: datetime | None = None,
        stopped: bool | None = None,
        idle: bool | None = None,
    ) -> None:
        try:
            beat = Heartbeat(
                at=at,
                pid=self._pid,
                host=self._host,
                cycle=cycle,
                last=last,
                limit_seconds=math.ceil(min(limit, MAX_LIMIT)),
                step=step,
                run=run,
                step_started_at=None if step is None else at,
                sleeping_until=sleeping_until,
                stopped=stopped,
                idle=idle,
                started_at=self._started_at,
                boot=self._boot,
                resumed=True if self._resumed and step == STARTING else None,
                slots=self._slots(),
                waiting=self._waits(),
            )
            fields = {
                name: value.isoformat() if isinstance(value, datetime) else value
                for name, value in beat
                if value is not None and name not in ("slots", "waiting")
            }
            if beat.slots:
                fields["slots"] = [slot.model_dump(mode="json") for slot in beat.slots]
            if beat.waiting:
                fields["waiting"] = [wait.model_dump(mode="json") for wait in beat.waiting]
            write_atomically(self._path, json.dumps(fields, sort_keys=True) + "\n")
        except Exception as error:
            self._say(f"loop: the heartbeat was not written ({type(error).__name__})")
            return
        if self._observer is not None:
            try:
                self._observer(beat)
            except Exception as error:
                self._say(f"loop: the heartbeat's observer failed ({type(error).__name__})")

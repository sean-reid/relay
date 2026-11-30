"""The loop's heartbeat file: what it is doing, and how long that may take before it is hung."""

import json
import math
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
    UNREAD_ATTEMPT,
    UNREAD_VERIFICATION,
)
from relay_controller.loop_state import HEARTBEAT, write_atomically
from relay_controller.loop_steps import Step
from relay_domain.events import UtcDatetime

HOLD = "hold"
MAX_PID = 2**31
STEP_LIMITS = {
    Step.CONTROL: CONTROL_LIMIT,
    Step.REQUEST: REQUEST_LIMIT,
    Step.PUBLISH: PUBLISH_LIMIT,
}


def short_host(name: str) -> str:
    """A machine's name without its domain and in lower case, so `Name.local` and `name` agree."""
    return name.split(".")[0].lower()


def this_host() -> str:
    return short_host(socket.gethostname()) or "unknown"


class Heartbeat(BaseModel):
    """One write of `loop/heartbeat.json`. `limit_seconds` counts from `at`.

    `stopped` is set by a loop that returned because it was asked to.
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


class Beacon:
    """Writes the heartbeat. A write that fails is told to `say` and never raises."""

    def __init__(
        self,
        root: Path,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        pid: int,
        host: str | None = None,
    ) -> None:
        self._path = root / HEARTBEAT
        self._clock = clock
        self._say = say
        self._pid = pid
        self._host = short_host(host) if host else this_host()

    def step(
        self, cycle: int, last: str, step: Step, run_id: str, carry: Callable[[], float]
    ) -> None:
        """Before `step` on a run; `carry` says how long a carry may take."""
        try:
            limit = carry() if step is Step.CARRY else STEP_LIMITS[step]
        except Exception:
            limit = UNREAD_ATTEMPT + UNREAD_VERIFICATION
        self._write(self._clock(), cycle, last, limit, step.value, run_id)

    def hold(self, cycle: int, last: str, run_id: str) -> None:
        """Before the caller's hook is asked about a run; it may build an image."""
        self._write(self._clock(), cycle, last, HOLD_LIMIT, HOLD, run_id)

    def between(self, cycle: int, last: str) -> None:
        """After a cycle's work, before the next step."""
        self._write(self._clock(), cycle, last, BETWEEN_LIMIT)

    def idle(self, cycle: int, last: str, seconds: float) -> None:
        """Before sleeping `seconds`; the loop is presumed hung `IDLE_MARGIN` after it should wake."""
        now = self._clock()
        until = now + timedelta(seconds=seconds)
        self._write(now, cycle, last, seconds + IDLE_MARGIN, sleeping_until=until)

    def stopped(self, cycle: int, last: str) -> None:
        """The loop is returning because it was asked to, not because it died."""
        self._write(self._clock(), cycle, last, BETWEEN_LIMIT, stopped=True)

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
            )
            fields = {
                name: value.isoformat() if isinstance(value, datetime) else value
                for name, value in beat
                if value is not None
            }
            write_atomically(self._path, json.dumps(fields, sort_keys=True) + "\n")
        except Exception as error:
            self._say(f"loop: the heartbeat was not written ({type(error).__name__})")

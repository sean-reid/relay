"""The loop's heartbeat file: what it is doing, and how long that may take before it is hung."""

import json
import math
import socket
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from relay_controller.loop_state import HEARTBEAT, write_atomically
from relay_controller.loop_steps import Step
from relay_domain.events import UtcDatetime

HOUR = 3600.0
CARRY_MARGIN = HOUR
CARRY_FALLBACK_HOURS = 24
CONTROL_LIMIT = 15 * 60.0
REQUEST_LIMIT = 15 * 60.0
PUBLISH_LIMIT = 30 * 60.0
BETWEEN_LIMIT = 10 * 60.0
IDLE_MARGIN = 10 * 60.0

STEP_LIMITS = {
    Step.CONTROL: CONTROL_LIMIT,
    Step.REQUEST: REQUEST_LIMIT,
    Step.PUBLISH: PUBLISH_LIMIT,
}


class Heartbeat(BaseModel):
    """One write of `loop/heartbeat.json`. `limit_seconds` counts from `at`."""

    model_config = ConfigDict(frozen=True)

    at: UtcDatetime
    pid: int = Field(gt=0)
    host: str = Field(min_length=1)
    cycle: int = Field(ge=0)
    last: str
    limit_seconds: float = Field(gt=0)
    step: str | None = None
    run: str | None = None
    step_started_at: UtcDatetime | None = None
    sleeping_until: UtcDatetime | None = None


def carry_limit(attempt_hours: int) -> float:
    return attempt_hours * HOUR + CARRY_MARGIN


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
        self._host = host or socket.gethostname() or "unknown"

    def step(
        self,
        cycle: int,
        last: str,
        step: Step,
        run_id: str,
        attempt_hours: Callable[[], int],
    ) -> None:
        """Before `step` on a run; a carry may take the run's attempt hours and a margin."""
        try:
            limit = carry_limit(attempt_hours()) if step is Step.CARRY else STEP_LIMITS[step]
        except Exception:
            limit = carry_limit(CARRY_FALLBACK_HOURS)
        self._write(self._clock(), cycle, last, limit, step, run_id)

    def between(self, cycle: int, last: str) -> None:
        """After a cycle's work, before the next step or the idle wait."""
        self._write(self._clock(), cycle, last, BETWEEN_LIMIT)

    def idle(self, cycle: int, last: str, seconds: float) -> None:
        """Before sleeping `seconds`; the loop is presumed hung `IDLE_MARGIN` after it should wake."""
        now = self._clock()
        until = now + timedelta(seconds=seconds)
        self._write(now, cycle, last, seconds + IDLE_MARGIN, sleeping_until=until)

    def _write(
        self,
        at: datetime,
        cycle: int,
        last: str,
        limit: float,
        step: Step | None = None,
        run: str | None = None,
        sleeping_until: datetime | None = None,
    ) -> None:
        try:
            beat = Heartbeat(
                at=at,
                pid=self._pid,
                host=self._host,
                cycle=cycle,
                last=last,
                limit_seconds=math.ceil(limit),
                step=None if step is None else step.value,
                run=run,
                step_started_at=None if step is None else at,
                sleeping_until=sleeping_until,
            )
            fields = {
                name: value.isoformat() if isinstance(value, datetime) else value
                for name, value in beat
                if value is not None
            }
            write_atomically(self._path, json.dumps(fields, sort_keys=True) + "\n")
        except Exception as error:
            self._say(f"loop: the heartbeat was not written ({type(error).__name__})")

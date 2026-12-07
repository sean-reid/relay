"""What the lifecycle function did about a hung machine, kept beside the lifecycle record.

Only the function reads this, from an item the machine never loads, so it may change without a
machine release.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime

ENTRIES_LIMIT = 50
KEPT = timedelta(hours=48)


class Action(StrEnum):
    STOP = "stop"
    FORCE = "force"
    FAILED = "failed"
    GAVE_UP = "gave_up"


class Recovery(Contract):
    """One step taken for the boot that began at `launched_at`, at `at`."""

    launched_at: UtcDatetime
    at: UtcDatetime
    action: Action


class Recoveries(Contract):
    """The steps of the last two days, oldest first. `version` counts writes, starting at 0."""

    schema_version: Literal["1.0"]
    version: int = Field(ge=0)
    entries: tuple[Recovery, ...] = Field(max_length=ENTRIES_LIMIT)

    def of(self, launched_at: datetime) -> dict[Action, Recovery]:
        """The steps taken for one boot, by action."""
        return {e.action: e for e in self.entries if e.launched_at == launched_at}

    def stops_since(self, since: datetime) -> list[Recovery]:
        return [e for e in self.entries if e.action is Action.STOP and e.at >= since]

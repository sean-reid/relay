"""The steps the loop has running in slots, kept apart from the loop's lifecycle record.

Only the loop writes it and only the lifecycle function reads it, from an item of its own, so
every released reader of the lifecycle record loads that record unchanged.
"""

from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import ConfigDict, Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId, Slug
from relay_domain.lifecycle import HOST_PATTERN, RUN_ID_LENGTH, STEP_PATTERN, LifecycleRecord

BEAT_SILENT = timedelta(minutes=20)
SLOT_LIMIT = 16
WAIT_LIMIT = 64
REASON_LENGTH = 120
SLOT_SECONDS_LIMIT = 48 * 3600.0
# A loop, the lifecycle function and the API are different releases; a key a newer one adds is skipped.
READS_NEWER = ConfigDict(extra="ignore", frozen=True)


class RunningSlot(Contract):
    """A step running in a slot: its run, its task when the run has several steps at once, its
    step, when it began, and how long it may take."""

    model_config = READS_NEWER

    run_id: RunId = Field(max_length=RUN_ID_LENGTH)
    task_id: Slug | None = Field(default=None, exclude_if=lambda task: task is None)
    step: str = Field(pattern=STEP_PATTERN)
    started_at: UtcDatetime
    limit_seconds: float = Field(gt=0, le=SLOT_SECONDS_LIMIT, allow_inf_nan=False)

    def overdue_since(self, grace: timedelta) -> datetime:
        """When the step passed its limit and `grace`."""
        return self.started_at + timedelta(seconds=self.limit_seconds) + grace


class SlotWait(Contract):
    """A run, or one task of it, whose step waits for a slot since `since`, and why."""

    model_config = READS_NEWER

    run_id: RunId = Field(max_length=RUN_ID_LENGTH)
    task_id: Slug | None = Field(default=None, exclude_if=lambda task: task is None)
    reason: str = Field(min_length=1, max_length=REASON_LENGTH)
    since: UtcDatetime


class RunningSlots(Contract):
    """The steps running in the loop's slots on `host` as of `at`, oldest first, and the runs
    waiting for one, longest first."""

    model_config = READS_NEWER

    schema_version: Literal["1.0"]
    at: UtcDatetime
    host: str = Field(pattern=HOST_PATTERN)
    slots: tuple[RunningSlot, ...] = Field(max_length=SLOT_LIMIT)
    waiting: tuple[SlotWait, ...] = Field(default=(), max_length=WAIT_LIMIT)

    @model_validator(mode="after")
    def _one_each(self) -> Self:
        if len({(slot.run_id, slot.task_id) for slot in self.slots}) != len(self.slots):
            raise ValueError("a task has one step in a slot, and a run one step without a task")
        return self


def current_slots(
    launched_at: datetime,
    record: LifecycleRecord | None,
    listed: RunningSlots | None,
    now: datetime,
) -> RunningSlots | None:
    """`listed` when it counts at `now`: the loop's own beat is fresh and not marked stopped, and
    the list was written this boot, less than `BEAT_SILENT` ago and after the loop's last sleep
    record. Otherwise None."""
    beat = None if record is None else record.beat
    if beat is None or listed is None or beat.at < launched_at or beat.stopped is not None:
        return None
    if now - beat.at >= BEAT_SILENT or listed.at < launched_at or now - listed.at >= BEAT_SILENT:
        return None
    sleep = record.sleep if record is not None else None
    if sleep is not None and sleep.slept_at >= listed.at:
        return None
    return listed

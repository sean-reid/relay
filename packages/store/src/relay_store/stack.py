"""The milestone and stack records of a run, and what both stores decide the same way."""

import re
from typing import Protocol

from relay_domain.events import StaleVersionError
from relay_domain.stacking import MilestoneRecord, StackRecord

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ABSENT = -1


class StackRecords(Protocol):
    """Each record is stored under its run, compare-and-set on `version`.

    `expected_version` None means the record must not exist yet and the saved record has
    version 0. Any other value must equal the stored version, and the saved record carries
    that value plus one; the version on the record passed in is ignored. A save that finds
    another version raises `StaleVersionError`, with `ABSENT` standing for no record. Every
    call on a run the store does not have raises `UnknownRunError`, and a milestone id that
    is not a slug raises `ValueError`. A stored record that does not load raises
    `DamagedStackRecordError`.
    """

    def milestone(self, run_id: str, milestone_id: str) -> MilestoneRecord | None: ...

    def milestones(self, run_id: str) -> tuple[MilestoneRecord, ...]:
        """Every milestone record of the run, ordered by milestone id."""
        ...

    def save_milestone(
        self, record: MilestoneRecord, expected_version: int | None
    ) -> MilestoneRecord: ...

    def stack(self, run_id: str) -> StackRecord | None: ...

    def save_stack(self, record: StackRecord, expected_version: int | None) -> StackRecord: ...


def require_slug(milestone_id: str) -> str:
    if SLUG.fullmatch(milestone_id) is None:
        raise ValueError(f"{milestone_id!r} is not a milestone id")
    return milestone_id


def next_version(expected_version: int | None) -> int:
    return 0 if expected_version is None else expected_version + 1


def stale(expected_version: int | None, actual: int | None) -> StaleVersionError:
    return StaleVersionError(
        ABSENT if expected_version is None else expected_version,
        ABSENT if actual is None else actual,
    )

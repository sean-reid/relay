"""The milestone and stack records of a run, and what both stores decide the same way."""

import re
from datetime import datetime
from typing import Any, Protocol

from relay_domain.events import StaleVersionError
from relay_domain.stacking import MilestoneRecord, MilestoneState, StackRecord, validate_move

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


IDENTITY = ("run_id", "milestone_id", "version", "state", "updated_at", "schema_version")
CLEARED_ON_PENDING: dict[str, Any] = {
    "head": None,
    "base": None,
    "merged_head": None,
    "checks": (),
    "branch": None,
    "pull_request": None,
    "problem": None,
}


def move_milestone(
    stack: StackRecords,
    record: MilestoneRecord,
    target: MilestoneState,
    at: datetime,
    **changes: Any,
) -> MilestoneRecord:
    """Save `record` moved to `target` with `changes` applied, and return what was saved.

    The move must be in the table and the result must validate, or nothing is written. The save
    compares `record.version`, so a record another writer moved first raises `StaleVersionError`.
    `changes` never carries the identity, version, state, or time of the record. A move to
    pending clears every build fact, check, branch, pull request, and problem, and takes no
    changes to them.
    """
    for key in IDENTITY:
        if key in changes:
            raise ValueError(f"a move cannot set {key}")
    validate_move(record.state, target)
    if target is MilestoneState.PENDING:
        for key in CLEARED_ON_PENDING:
            if key in changes:
                raise ValueError(f"a move to pending clears {key} and cannot set it")
        changes = CLEARED_ON_PENDING
    moved = MilestoneRecord.model_validate(
        record.model_dump() | changes | {"state": target, "updated_at": at}
    )
    return stack.save_milestone(moved, expected_version=record.version)

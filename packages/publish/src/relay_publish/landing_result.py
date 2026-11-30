"""What `land_step` returns, and how a caller applies the record changes it asks for."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from relay_domain.stacking import MilestoneState, StackRecord


class Action(StrEnum):
    INTEGRATION_PUSHED = "integration branch pushed"
    MILESTONE_OPENED = "milestone branch pushed and its pull request opened"
    INTEGRATION_ADVANCED = "merged commit pushed to the integration branch"
    MILESTONE_MERGED = "milestone shown merged"
    INDEX_OPENED = "index pull request opened"
    INDEX_UPDATED = "index pull request updated"


class WaitKind(StrEnum):
    NOT_READY = "not ready"
    UNMERGED = "unmerged"


@dataclass(frozen=True)
class Stepped:
    """One thing was done or learned. The caller stores the changes, then calls again.

    `stack_changes` are fields of the stack record. `milestone_changes` are fields of the
    milestone `milestone_id`, moved to `target_state`. The record keeps a milestone's branch
    and pull request together, so pushing the branch and opening the pull request are one step.
    """

    what: Action
    stack_changes: Mapping[str, Any] = field(default_factory=dict)
    milestone_id: str | None = None
    milestone_changes: Mapping[str, Any] = field(default_factory=dict)
    target_state: MilestoneState | None = None


@dataclass(frozen=True)
class Waiting:
    """Nothing to store and nothing to send. `NOT_READY` is for the builder, a milestone before
    it is checked. `UNMERGED` is for GitHub: `pull_request` of `milestone_id` is not shown merged
    though the integration branch holds its commits, and `head` is the commit GitHub shows.
    The caller counts `UNMERGED` results in a row for one `(milestone_id, pull_request)`.
    """

    kind: WaitKind
    reason: str
    milestone_id: str
    pull_request: int | None = None
    head: str | None = None


@dataclass(frozen=True)
class Published:
    """Every milestone is merged, failed, or empty, and the index pull request is current.

    A non-empty `failed` means the run ends incomplete. `empty` names milestones that added
    nothing to the integration branch; their records stay checked.
    """

    index_url: str
    failed: tuple[str, ...] = ()
    empty: tuple[str, ...] = ()


@dataclass(frozen=True)
class NothingLanded:
    """No milestone was merged, so there is nothing to index."""

    failed: tuple[str, ...] = ()
    empty: tuple[str, ...] = ()


Step = Stepped | Waiting | Published | NothingLanded


def stack_after(record: StackRecord, step: Stepped, at: datetime) -> StackRecord:
    """The stack record with `step`'s changes applied, ready for `save_stack`."""
    return StackRecord.model_validate(
        record.model_dump() | dict(step.stack_changes) | {"updated_at": at}
    )

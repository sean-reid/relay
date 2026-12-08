"""What relay keeps about a run's integration branch and each milestone merged into it.

Each record holds the facts a step leaves behind, so a rerun after a crash reads what is done
before it asks GitHub.
"""

import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import CheckOutcome
from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import (
    RUN_ID_PATTERN,
    SLUG_PATTERN,
    BranchName,
    CommitId,
    RunId,
    Sha256,
    Slug,
)
from relay_domain.tasks import CheckRecord

PROBLEM_LENGTH = 300
_PROBLEM = (
    "One sentence in the controller's own words about the step that failed. It is bounded and "
    "never carries worker output."
)


class MilestoneState(StrEnum):
    PENDING = "pending"
    BUILT = "built"
    CHECKED = "checked"
    PUBLISHED = "published"
    MERGED = "merged"
    FAILED = "failed"


MILESTONE_TRANSITIONS: dict[MilestoneState, frozenset[MilestoneState]] = {
    MilestoneState.PENDING: frozenset({MilestoneState.BUILT, MilestoneState.FAILED}),
    MilestoneState.BUILT: frozenset(
        {MilestoneState.CHECKED, MilestoneState.FAILED, MilestoneState.PENDING}
    ),
    MilestoneState.CHECKED: frozenset(
        {MilestoneState.PUBLISHED, MilestoneState.FAILED, MilestoneState.PENDING}
    ),
    MilestoneState.PUBLISHED: frozenset(
        {MilestoneState.MERGED, MilestoneState.FAILED, MilestoneState.PENDING}
    ),
    MilestoneState.MERGED: frozenset(),
    MilestoneState.FAILED: frozenset({MilestoneState.PENDING}),
}


class IllegalMilestoneMoveError(ValueError):
    def __init__(self, current: MilestoneState, target: MilestoneState) -> None:
        super().__init__(f"a milestone cannot move from {current.value} to {target.value}")
        self.current = current
        self.target = target


def validate_move(current: MilestoneState, target: MilestoneState) -> None:
    """Raise `IllegalMilestoneMoveError` unless the table allows the move."""
    if target not in MILESTONE_TRANSITIONS[current]:
        raise IllegalMilestoneMoveError(current, target)


BRANCH_PREFIX = "relay/run-"


def run_prefix(run_id: str) -> str:
    """The branch prefix of a run: `relay/run-` and the first eight characters of its id."""
    if not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise ValueError(f"{run_id!r} is not a run id, so it names no branch")
    return f"{BRANCH_PREFIX}{run_id[:8]}"


def integration_branch(run_id: str) -> str:
    return f"{run_prefix(run_id)}/integration"


def milestone_branch(run_id: str, milestone_id: str) -> str:
    if not re.fullmatch(SLUG_PATTERN, milestone_id):
        raise ValueError(f"{milestone_id!r} is not a milestone id, so it names no branch")
    return f"{run_prefix(run_id)}/m/{milestone_id}"


class PullRequestRef(Contract):
    number: int = Field(ge=1)
    url: str = Field(pattern=r"^https://\S+$", max_length=500)


class MilestoneRecord(Contract):
    """One milestone of a run, from nothing done to merged into the integration branch.

    `head` is the commit that is the milestone's tasks merged together. `base` is the
    integration branch's commit it is merged onto. `merged_head` is the merge of `head` onto
    `base`, written before anything is pushed. `checks` ran on `merged_head`. `version` counts
    saves, starting at 0, and is what a save compares.

    A milestone fails on the integration branch after its tasks were accepted. It is recorded
    failed with the reason, the milestones that depend on it are cancelled, and the run ends
    incomplete. The reason is `problem`, a check that did not pass, or both. A merge conflict
    or a refused push leaves no merged commit, so a failed milestone may carry no build facts.
    One that failed after it was published keeps its branch and pull request. Moving back to
    pending drops every build fact, check, branch, and pull request reference, so a rebuild
    starts from nothing and opens a new pull request.
    """

    schema_version: Literal["1.0"]
    run_id: RunId
    milestone_id: Slug
    state: MilestoneState
    version: int = Field(ge=0)
    updated_at: UtcDatetime
    head: CommitId | None = None
    base: CommitId | None = None
    merged_head: CommitId | None = None
    checks: tuple[CheckRecord, ...] = ()
    branch: BranchName | None = None
    pull_request: PullRequestRef | None = None
    merged_at: UtcDatetime | None = None
    problem: str | None = Field(
        default=None, min_length=1, max_length=PROBLEM_LENGTH, description=_PROBLEM
    )

    @model_validator(mode="after")
    def _fields_agree_with_state(self) -> Self:
        built = (self.head, self.base, self.merged_head)
        state = self.state
        failed = state is MilestoneState.FAILED
        if state is MilestoneState.PENDING:
            self._require(not any(built) and not self.checks, "has no build facts or checks")
        elif failed:
            self._require(
                all(built) or not any(built), "records all or none of head, base, and merged_head"
            )
        else:
            self._require(all(built), "records head, base, and merged_head")
        if state in (MilestoneState.PENDING, MilestoneState.BUILT):
            self._require(not self.checks, "has no checks")
        if state in (MilestoneState.CHECKED, MilestoneState.PUBLISHED, MilestoneState.MERGED):
            self._require(
                bool(self.checks) and all(c.outcome is CheckOutcome.PASSED for c in self.checks),
                "records checks that all passed",
            )
        if failed:
            self._require(
                self.problem is not None
                or any(c.outcome is not CheckOutcome.PASSED for c in self.checks),
                "records a problem or a check that did not pass",
            )
        if any(check.commit != self.merged_head for check in self.checks):
            raise ValueError(
                f"milestone {self.milestone_id} has a check that ran on another commit"
            )
        if failed:
            self._require(
                (self.branch is None) == (self.pull_request is None),
                "records its branch and pull request together",
            )
            self._require(
                self.branch is None or all(built),
                "records a pull request only with head, base, and merged_head",
            )
        else:
            pushed = state in (MilestoneState.PUBLISHED, MilestoneState.MERGED)
            self._require(
                (self.branch is not None and self.pull_request is not None)
                if pushed
                else (self.branch is None and self.pull_request is None),
                "records its branch and pull request"
                if pushed
                else "has no branch or pull request",
            )
        merged = state is MilestoneState.MERGED
        self._require(
            (self.merged_at is not None) if merged else (self.merged_at is None),
            "records when it merged" if merged else "has no merge time",
        )
        if merged:
            self._require(self.problem is None, "has no problem")
        return self

    def _require(self, holds: bool, what: str) -> None:
        if not holds:
            raise ValueError(f"milestone {self.milestone_id} is {self.state.value} and {what}")


class StackRecord(Contract):
    """A run's integration branch. `integration_head` is the commit relay last advanced it to.

    `index_body_sha256` is the hash of the index pull request's body as last sent.
    """

    schema_version: Literal["1.0"]
    run_id: RunId
    version: int = Field(ge=0)
    updated_at: UtcDatetime
    integration_branch: BranchName
    integration_head: CommitId | None = None
    index_pull_request: PullRequestRef | None = None
    index_body_sha256: Sha256 | None = None
    problem: str | None = Field(
        default=None, min_length=1, max_length=PROBLEM_LENGTH, description=_PROBLEM
    )

    @model_validator(mode="after")
    def _index_has_a_body(self) -> Self:
        if (self.index_pull_request is None) != (self.index_body_sha256 is None):
            raise ValueError(
                "the index pull request and the hash of its body are recorded together"
            )
        return self

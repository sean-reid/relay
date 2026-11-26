"""What a worker hands back. Its claims are inputs to verification, never acceptance."""

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from relay_domain.acceptance import CheckOutcome
from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, RelativePath, Sha256, Slug


class ResultStatus(StrEnum):
    CANDIDATE = "candidate"
    BLOCKED = "blocked"
    FAILED = "failed"


class Artifact(Contract):
    path: RelativePath
    sha256: Sha256
    description: str = ""


class ClaimedCheck(Contract):
    check_id: Slug
    outcome: CheckOutcome
    note: str = ""


class ProposedDecision(Contract):
    summary: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    changes_scope: bool
    changes_theorem_meaning: bool
    changes_budget: bool


class TaskResult(Contract):
    status: ResultStatus
    summary: str = Field(min_length=1)
    candidate_commit: CommitId | None
    artifacts: tuple[Artifact, ...]
    checks_claimed: tuple[ClaimedCheck, ...]
    uncertainties: tuple[str, ...]
    proposed_decisions: tuple[ProposedDecision, ...]
    next_context: str

    @model_validator(mode="after")
    def _candidate_has_commit(self) -> Self:
        if self.status is ResultStatus.CANDIDATE and self.candidate_commit is None:
            raise ValueError("a candidate result names its commit")
        return self

    @property
    def needs_owner(self) -> bool:
        return any(
            decision.changes_scope or decision.changes_theorem_meaning or decision.changes_budget
            for decision in self.proposed_decisions
        )

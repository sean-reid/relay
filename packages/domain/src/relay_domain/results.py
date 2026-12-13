"""What a worker hands back. Its claims are inputs to verification, never acceptance."""

from enum import StrEnum
from typing import Any, Self

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from relay_domain.acceptance import CheckOutcome
from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, RelativePath, RunId, Sha256, Slug
from relay_domain.questions import MAX_QUESTIONS, AskedQuestion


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
    """What the controller stores of a worker's result.

    `flagged` holds decisions the worker raised that the controller checked past instead of
    asking about. `reported_status` is the status the worker gave when the controller stored
    another, and `unsent` the text of each question that was not put to the owner.
    `budget_spent` says a limit later attempts share is used up. `too_big` says the worker
    could not finish the task in one attempt and wants it split; only a failed result says so.
    """

    status: ResultStatus
    summary: str = Field(min_length=1)
    subject: str | None = None
    candidate_commit: CommitId | None
    artifacts: tuple[Artifact, ...]
    checks_claimed: tuple[ClaimedCheck, ...]
    uncertainties: tuple[str, ...]
    proposed_decisions: tuple[ProposedDecision, ...]
    next_context: str
    questions: tuple[AskedQuestion, ...] = Field(default=(), max_length=MAX_QUESTIONS)
    flagged: tuple[ProposedDecision, ...] = ()
    budget_spent: bool = False
    reported_status: ResultStatus | None = None
    unsent: tuple[str, ...] = ()
    too_big: bool = False

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A result that is not too big serializes as before the flag existed."""
        data: dict[str, Any] = handler(self)
        if not data.get("too_big"):
            data.pop("too_big", None)
        return data

    @model_validator(mode="after")
    def _candidate_has_commit(self) -> Self:
        if self.too_big and self.status is not ResultStatus.FAILED:
            raise ValueError("only a failed result is too big")
        if (self.status is ResultStatus.CANDIDATE) != (self.candidate_commit is not None):
            raise ValueError("a candidate result names its commit, and only a candidate does")
        claimed = [claim.check_id for claim in self.checks_claimed]
        if len(set(claimed)) != len(claimed):
            raise ValueError("a check is claimed twice")
        return self

    @property
    def asks(self) -> bool:
        """Whether the worker stopped to ask the owner, by status, by proposal, or by question."""
        return self.status is ResultStatus.BLOCKED or self.needs_owner or bool(self.questions)

    @property
    def needs_owner(self) -> bool:
        return any(
            decision.changes_scope or decision.changes_theorem_meaning or decision.changes_budget
            for decision in self.proposed_decisions
        )


class SubmittedResult(Contract):
    """A result as the controller receives it, bound to the attempt that produced it.

    The binding comes from the trusted launch record, never from the worker's own output.
    """

    run_id: RunId
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    holder: str = Field(min_length=1)
    fencing_token: int = Field(ge=1)
    input_revision: Sha256
    result: TaskResult

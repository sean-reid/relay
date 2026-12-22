"""The files the host and the sandboxed agent exchange, and what the worker keeps as evidence."""

import json
from typing import Any, Literal

from pydantic import Field, model_validator

from relay_controller.worker import Answered, Feedback
from relay_domain.base import Contract
from relay_domain.breaker import BreakerReport
from relay_domain.evidence import Evidence as Evidence
from relay_domain.questions import MAX_QUESTIONS, AskedQuestion, QuestionKind
from relay_domain.results import ClaimedCheck, ProposedDecision, ResultStatus
from relay_domain.review import ReviewVerdict
from relay_domain.routes import Route as Route
from relay_domain.splitting import SplitPlan

EFFORTS = ("low", "medium", "high", "xhigh", "max")


def encode_evidence(evidence: Evidence) -> bytes:
    """The bytes an evidence file holds. The rung is written only for an escalated attempt."""
    data = evidence.model_dump(mode="json", exclude=None if evidence.escalated else {"rung"})
    return (json.dumps(data, indent=2) + "\n").encode()


ReportedKind = Literal[
    QuestionKind.CONFLICT,
    QuestionKind.SCOPE,
    QuestionKind.DEPENDENCY,
    QuestionKind.OTHER,
]


class ReportedQuestion(AskedQuestion):
    """A question the schema offers the agent: only kinds that are a decision for the owner."""

    kind: ReportedKind


class Report(Contract):
    """What the agent reports: a task result without the commit and the artifacts, which the
    host sets."""

    status: ResultStatus
    summary: str = Field(min_length=1)
    subject: str | None = None
    checks_claimed: tuple[ClaimedCheck, ...]
    uncertainties: tuple[str, ...]
    proposed_decisions: tuple[ProposedDecision, ...]
    next_context: str
    questions: tuple[AskedQuestion, ...] = Field(default=(), max_length=MAX_QUESTIONS)
    too_big: bool = Field(
        default=False,
        description=(
            "Set with status failed when the task cannot be done as one piece within its "
            "budget and paths and the prompt says it may be split. Leave false when you gave "
            "up, are blocked, or finished."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _only_a_failure_is_too_big(cls, data: Any) -> Any:
        """A flag on any other status means nothing, so the attempt is an ordinary one."""
        if isinstance(data, dict) and data.get("too_big") and data.get("status") != "failed":
            return {**data, "too_big": False}
        return data


class ShownReport(Report):
    """The report as the schema shows it to the agent. A report is read with every kind, so a
    question of a kind not offered is dropped by the controller, never a reason to crash."""

    questions: tuple[ReportedQuestion, ...] = Field(default=(), max_length=MAX_QUESTIONS)


def plan_schema() -> dict[str, Any]:
    """The schema of a split plan as the agent is shown it: the budget is the controller's."""
    schema = SplitPlan.model_json_schema()
    del schema["properties"]["budget_usd"]
    return schema


def breaker_schema() -> dict[str, Any]:
    """The schema of a breaker's report as the agent is shown it."""
    return BreakerReport.model_json_schema()


def review_schema() -> dict[str, Any]:
    """The schema of a review's verdict as the agent is shown it."""
    return ReviewVerdict.model_json_schema()


class AssignmentFile(Contract):
    """What the host writes for the agent: `assignment.json`."""

    task_id: str
    kind: str = "code"
    attempt: int
    goal: str
    brief: str
    writable_paths: tuple[str, ...]
    feedback: tuple[Feedback, ...] = ()
    notes: tuple[str, ...] = ()
    answers: tuple[Answered, ...] = ()
    hints: tuple[str, ...] = ()
    environment_note: str = ""
    protected_paths: tuple[str, ...] = ()
    planning: bool = False
    breaking: bool = False
    reviewing: bool = False
    showing: str = ""
    may_split: bool = False
    acceptance_checks: tuple[str, ...] = ()
    environment: str = ""
    model: str
    effort: str
    max_output_tokens: int
    max_turns: int
    result_schema: dict[str, Any]


class SessionFile(Contract):
    """The few numbers and short strings kept from the agent's `session.json`."""

    subtype: str | None = None
    stop_reason: str | None = None
    is_error: bool | None = None
    api_error_status: int | None = None
    responses: int | None = None
    output_limit_responses: int | None = None
    reply_error: str | None = None
    last_stop: str | None = None
    text: str = ""
    turns: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, int] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()

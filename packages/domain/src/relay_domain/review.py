"""What a model that read a candidate's diff in a fresh context said, kept on the review attempt."""

from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import CommitId

MAX_FINDINGS = 10
MAX_FILE = 300
MAX_PROBLEM = 600
SHOWN_PROBLEM = 300
REVIEW_REJECTED = "the review did not pass the change"


class ReviewFinding(Contract):
    """One problem the review found, at a file and a line or range of lines."""

    file: str = Field(
        min_length=1, max_length=MAX_FILE, description="The path of the file, from the tree root."
    )
    line: int = Field(ge=1, description="The first line the problem is at.")
    end_line: int | None = Field(
        default=None, ge=1, description="The last line, when the problem spans a range."
    )
    problem: str = Field(
        min_length=1,
        max_length=MAX_PROBLEM,
        description="One or two plain sentences on what is wrong and why it matters.",
    )

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.end_line is not None and self.end_line < self.line:
            raise ValueError("a finding's end_line is not before its line")
        return self


class ReviewVerdict(Contract):
    """The review's answer: approve with no findings, or reject with at least one."""

    verdict: Literal["approve", "reject"] = Field(
        description="approve if the diff does what the task asks and nothing is wrong with it."
    )
    findings: tuple[ReviewFinding, ...] = Field(
        default=(),
        max_length=MAX_FINDINGS,
        description="Every problem that blocks the diff. Empty when approving.",
    )

    @model_validator(mode="after")
    def _agree(self) -> Self:
        if self.verdict == "reject" and not self.findings:
            raise ValueError("a rejection names at least one finding")
        if self.verdict == "approve" and self.findings:
            raise ValueError("an approval has no findings")
        return self

    @property
    def approved(self) -> bool:
        return self.verdict == "approve"


class ReviewRecord(Contract):
    """A review attempt: which attempt's candidate it judged, which models were involved, and the
    verdict once it arrived."""

    subject: str = Field(min_length=1)
    candidate: CommitId
    reviewer_model: str | None = None
    worker_model: str | None = None
    verdict: ReviewVerdict | None = None


def finding_text(finding: ReviewFinding) -> str:
    """One finding as a line: where it is, then what is wrong, on one line and cut short."""
    where = f"{finding.file}:{finding.line}"
    if finding.end_line is not None and finding.end_line != finding.line:
        where += f"-{finding.end_line}"
    problem = " ".join(finding.problem.split())
    if len(problem) > SHOWN_PROBLEM:
        problem = problem[:SHOWN_PROBLEM].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."
    return f"{where}: {problem}"


def rejection_detail(verdict: ReviewVerdict) -> str:
    """What the next attempt is told: the rejection, then one line for each finding."""
    return "\n".join([REVIEW_REJECTED, *(finding_text(item) for item in verdict.findings)])

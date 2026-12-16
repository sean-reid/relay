"""What `relay-controller grade` found about the tests a change adds, as a table and as JSON."""

import json
from dataclasses import dataclass, field
from enum import StrEnum

from relay_controller.prove_classify import Kind

SCHEMA_VERSION = 1


class Grade(StrEnum):
    MEANINGFUL = "meaningful"
    PASSES_AT_BASE = "passes_at_base"
    FAILS_AT_HEAD = "fails_at_head"
    UNREADABLE = "unreadable"
    NOT_JUDGED = "not_judged"


MEANINGS = {
    Grade.MEANINGFUL: "fails at base, passes at head",
    Grade.PASSES_AT_BASE: "already passes at base, so it proves nothing about the change",
    Grade.FAILS_AT_HEAD: "fails at head, so it cannot be judged",
    Grade.UNREADABLE: "could not be read",
    Grade.NOT_JUDGED: "not judged",
}
WEAK = "weaker: it does not import or build at base, so no assertion ran"


@dataclass(frozen=True)
class Finding:
    path: str
    test: str | None
    grade: Grade
    reason: str
    weak: bool = False

    @property
    def name(self) -> str:
        return self.path if self.test is None else f"{self.path}::{self.test}"


@dataclass(frozen=True)
class RunLine:
    where: str
    classification: Kind
    exit_status: int | None
    reason: str
    seconds: float


@dataclass
class Grading:
    repository: str
    base: str
    head: str
    merge_base: str
    language: str | None
    argv: tuple[str, ...] = ()
    runner: str | None = None
    runs: list[RunLine] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def judged(self) -> list[Finding]:
        return [item for item in self.findings if item.grade is not Grade.NOT_JUDGED]

    @property
    def meaningful(self) -> bool:
        """Every judged test fails at base and passes at head, and at least one was judged."""
        judged = self.judged
        return bool(judged) and all(item.grade is Grade.MEANINGFUL for item in judged)


def _meaning(item: Finding) -> str:
    said = MEANINGS[item.grade]
    return f"{said}; {WEAK}" if item.weak else said


def as_table(grading: Grading) -> str:
    lines = [
        f"merge base {grading.merge_base[:12]}, head {grading.head[:12]}"
        + (f", {grading.language}" if grading.language else ""),
    ]
    if grading.argv:
        lines.append("command: " + " ".join(grading.argv))
    for run in grading.runs:
        status = "no exit status" if run.exit_status is None else f"exit {run.exit_status}"
        lines.append(
            f"{run.where} run: {run.classification.value} ({status}, {run.seconds:.1f}s): "
            f"{run.reason}"
        )
    lines.extend(grading.notes)
    if not grading.findings:
        lines.append("no test file changed")
    for item in grading.findings:
        detail = f" ({item.reason})" if item.reason else ""
        lines.append(f"{item.grade.value:<14} {item.name}: {_meaning(item)}{detail}")
    counts = {grade: sum(1 for item in grading.findings if item.grade is grade) for grade in Grade}
    lines.append(", ".join(f"{count} {grade.value}" for grade, count in counts.items() if count))
    return "\n".join(line for line in lines if line)


def as_json(grading: Grading) -> str:
    document = {
        "schema_version": SCHEMA_VERSION,
        "repository": grading.repository,
        "base": grading.base,
        "head": grading.head,
        "merge_base": grading.merge_base,
        "language": grading.language,
        "argv": list(grading.argv),
        "runner": grading.runner,
        "meaningful": grading.meaningful,
        "notes": grading.notes,
        "runs": [
            {
                "where": run.where,
                "classification": run.classification.value,
                "exit_status": run.exit_status,
                "reason": run.reason,
                "seconds": run.seconds,
            }
            for run in grading.runs
        ],
        "tests": [
            {
                "path": item.path,
                "test": item.test,
                "grade": item.grade.value,
                "weak": item.weak,
                "reason": item.reason,
            }
            for item in grading.findings
        ],
    }
    return json.dumps(document, indent=2)

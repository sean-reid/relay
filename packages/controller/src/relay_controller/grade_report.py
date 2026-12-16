"""What `relay-controller grade` found about the tests a change adds, as a table and as JSON."""

import json
import re
from dataclasses import dataclass, field
from enum import StrEnum

from relay_controller.prove_classify import Kind

SCHEMA_VERSION = 2
OK = 0
PROBLEMS = 1
NOTHING_SHOWN = 6


class Grade(StrEnum):
    MEANINGFUL = "meaningful"
    PASSES_AT_BASE = "passes_at_base"
    FAILS_AT_HEAD = "fails_at_head"
    FAILS_TO_LOAD = "fails_to_load"
    UNREADABLE = "unreadable"
    NOT_JUDGED = "not_judged"


MEANINGS = {
    Grade.MEANINGFUL: "fails at base, passes at head",
    Grade.PASSES_AT_BASE: "already passes at base, so it proves nothing about the change",
    Grade.FAILS_AT_HEAD: "fails at head, so it cannot be judged",
    Grade.FAILS_TO_LOAD: "does not import or build at base, so no assertion ran and it shows "
    "little about the change",
    Grade.UNREADABLE: "could not be read",
    Grade.NOT_JUDGED: "not judged",
}
TAIL_LINES = 20
TAIL_LINE_CHARS = 200
TAIL_CHARS = 2000
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PROBLEM_GRADES = (Grade.PASSES_AT_BASE, Grade.FAILS_AT_HEAD, Grade.UNREADABLE)


@dataclass(frozen=True)
class Finding:
    path: str
    test: str | None
    grade: Grade
    reason: str

    @property
    def name(self) -> str:
        return self.path if self.test is None else f"{self.path}::{self.test}"


def log_tail(log: bytes) -> str:
    """The last lines of a run's log, with escapes and control characters removed, each line and
    the whole cut short."""
    text = ESCAPES.sub("", log.decode("utf-8", errors="replace"))
    lines = [
        "".join(c if c.isprintable() else " " for c in line)[:TAIL_LINE_CHARS]
        for line in text.splitlines()
    ]
    return "\n".join(line.rstrip() for line in lines[-TAIL_LINES:])[-TAIL_CHARS:].strip("\n")


@dataclass(frozen=True)
class RunLine:
    where: str
    classification: Kind
    exit_status: int | None
    reason: str
    seconds: float
    log_tail: str | None = None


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
    support: list[str] = field(default_factory=list)
    untouched: int = 0
    environment: str | None = None

    @property
    def exit_code(self) -> int:
        """0 when a test is meaningful and no graded test passes at base, fails at head or cannot
        be read; 1 when one does; 6 when nothing could be shown."""
        grades = {item.grade for item in self.findings}
        if grades & set(PROBLEM_GRADES):
            return PROBLEMS
        return OK if Grade.MEANINGFUL in grades else NOTHING_SHOWN

    @property
    def outcome(self) -> str:
        return {OK: "meaningful", PROBLEMS: "problems", NOTHING_SHOWN: "nothing_shown"}[
            self.exit_code
        ]


def as_table(grading: Grading) -> str:
    lines = [
        f"merge base {grading.merge_base[:12]}, head {grading.head[:12]}"
        + (f", {grading.language}" if grading.language else ""),
    ]
    if grading.argv:
        lines.append("command: " + " ".join(grading.argv))
    if grading.support:
        lines.append("support files laid over the base: " + ", ".join(grading.support))
    for run in grading.runs:
        status = "no exit status" if run.exit_status is None else f"exit {run.exit_status}"
        lines.append(
            f"{run.where} run: {run.classification.value} ({status}, {run.seconds:.1f}s): "
            f"{run.reason}"
        )
        if run.log_tail:
            lines.extend(f"    | {line}" for line in run.log_tail.splitlines())
    lines.extend(f"note: {note}" for note in grading.notes)
    if not grading.findings:
        lines.append("no test was added or changed")
    for item in grading.findings:
        detail = f" ({item.reason})" if item.reason else ""
        lines.append(f"{item.grade.value:<14} {item.name}: {MEANINGS[item.grade]}{detail}")
    if grading.untouched:
        lines.append(f"{grading.untouched} unchanged tests in the same files were not graded")
    counts = {grade: sum(1 for item in grading.findings if item.grade is grade) for grade in Grade}
    lines.append(", ".join(f"{count} {grade.value}" for grade, count in counts.items() if count))
    lines.append(f"outcome: {grading.outcome} (exit {grading.exit_code})")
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
        "environment": grading.environment,
        "runner": grading.runner,
        "outcome": grading.outcome,
        "exit_code": grading.exit_code,
        "notes": grading.notes,
        "support_files": grading.support,
        "untouched_tests": grading.untouched,
        "runs": [
            {
                "where": run.where,
                "classification": run.classification.value,
                "exit_status": run.exit_status,
                "reason": run.reason,
                "seconds": run.seconds,
                "log_tail": run.log_tail,
            }
            for run in grading.runs
        ],
        "tests": [
            {
                "path": item.path,
                "test": item.test,
                "grade": item.grade.value,
                "reason": item.reason,
            }
            for item in grading.findings
        ],
    }
    return json.dumps(document, indent=2)

"""The result of proving a handoff, as a table for a person and as one JSON document."""

import json
from dataclasses import dataclass, field

from relay_controller.prove_classify import Kind

SCHEMA_VERSION = "1.0"
HEADERS = ("task", "check", "kind", "result", "status", "seconds", "reason")


@dataclass(frozen=True)
class CheckLine:
    task: str
    check: str
    kind: str
    classification: Kind
    exit_status: int | None
    reason: str
    seconds: float
    structure: str | None = None
    caution: str | None = None

    @property
    def good(self) -> bool:
        if self.classification is Kind.NOT_EXECUTED:
            return self.structure == "ok"
        return self.classification is Kind.FAILS


@dataclass(frozen=True)
class Report:
    commit: str
    lines: list[CheckLine] = field(default_factory=list)

    @property
    def proven(self) -> bool:
        return all(line.good for line in self.lines)


def as_json(report: Report) -> str:
    tasks: dict[str, list[dict[str, object]]] = {}
    for line in report.lines:
        entry: dict[str, object] = {
            "id": line.check,
            "kind": line.kind,
            "classification": line.classification.value,
            "exit_status": line.exit_status,
            "reason": line.reason,
            "seconds": line.seconds,
            "caution": line.caution,
        }
        if line.structure is not None:
            entry["structure"] = line.structure
        tasks.setdefault(line.task, []).append(entry)
    document = {
        "schema_version": SCHEMA_VERSION,
        "commit": report.commit,
        "proven": report.proven,
        "tasks": [{"id": task, "checks": checks} for task, checks in tasks.items()],
    }
    return json.dumps(document, indent=2)


def as_table(report: Report) -> str:
    rows = [HEADERS] + [
        (
            line.task,
            line.check,
            line.kind,
            line.classification.value + ("*" if line.caution else ""),
            "-" if line.exit_status is None else str(line.exit_status),
            f"{line.seconds:.1f}",
            line.reason,
        )
        for line in report.lines
    ]
    widths = [max(len(row[at]) for row in rows) for at in range(len(HEADERS) - 1)]
    text = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=False))
        + "  "
        + row[-1]
        for row in rows
    ]
    verdict = "every check fails as a check" if report.proven else "not proven"
    notes = [f"* {line.check}: {line.caution}" for line in report.lines if line.caution]
    return "\n".join([f"commit {report.commit}", *text, *notes, "", verdict])

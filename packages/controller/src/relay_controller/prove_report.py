"""The result of proving a handoff, as a table for a person and as one JSON document."""

import json
from dataclasses import dataclass, field

from relay_controller.prove_classify import Kind, clipped
from relay_controller.prove_expected import Expectation
from relay_domain.proof import (
    PROOF_CAUTION_VERSION,
    PROOF_FAKES_VERSION,
    PROOF_REFACTOR_VERSION,
    PROOF_SCHEMA_VERSION,
    ProofCheck,
    ProofDocument,
    ProofTask,
    Rejects,
    Runner,
    Strength,
    cautioned,
)

LOCAL_NOTE = (
    "runner: local; the checks ran on this machine with its tools, not in the worker's image"
)
HEADERS = ("task", "check", "kind", "result", "strength", "status", "seconds", "reason")
LEGEND = (
    "strong: fails now with its held-out files, and nothing it runs is the worker's to change",
    "adequate: fails now, and protected paths cover every file it runs or reads",
    "weak: fails now, but it runs or reads a file the worker may write, or what it runs "
    "cannot be told, or no file it runs is protected, or its exit status is not 1",
    "guard: a regression guard that passes now beside a check that fails now, or on a refactor "
    "task alone",
    "unproven: a Lean check not executed, or a check that did not fail as a check",
)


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
    guard: bool = False
    strength: Strength = Strength.UNPROVEN
    ok: bool = False
    advice: str | None = None
    expectation: Expectation | None = None
    evidence: str | None = None
    note: str | None = None
    rejects: Rejects | None = None


@dataclass(frozen=True)
class TaskLine:
    strength: Strength
    reason: str
    fakes: str | None = None
    refactor: bool = False


@dataclass(frozen=True)
class Report:
    commit: str
    acceptance_sha256: str
    manifest_sha256: str
    held_out_sha256: dict[str, str]
    lines: list[CheckLine] = field(default_factory=list)
    tasks: dict[str, TaskLine] = field(default_factory=dict)
    runner: Runner | None = None

    @property
    def proven(self) -> bool:
        return all(line.ok for line in self.lines)


def _caution(line: CheckLine) -> str | None:
    """The line's own caution, or the warning that its test report is incomplete."""
    if line.caution is not None or line.evidence is None:
        return line.caution
    return clipped(f"its test report is incomplete, {line.evidence}")


def document(report: Report) -> ProofDocument:
    """The proof document: schema 3.1 when a check that does not fail carries a caution, 3.2
    when a check was tried against trivial wrong implementations, and 3.3 when a task is a
    refactor."""
    newer = any(cautioned(line.classification.value, _caution(line)) for line in report.lines)
    fakes = any(line.rejects is not None for line in report.lines) or any(
        found.fakes is not None for found in report.tasks.values()
    )
    refactor = any(found.refactor for found in report.tasks.values())
    return ProofDocument(
        schema_version=PROOF_REFACTOR_VERSION
        if refactor
        else PROOF_FAKES_VERSION
        if fakes
        else PROOF_CAUTION_VERSION
        if newer
        else PROOF_SCHEMA_VERSION,
        commit=report.commit,
        acceptance_sha256=report.acceptance_sha256,
        manifest_sha256=report.manifest_sha256,
        held_out_sha256=report.held_out_sha256,
        proven=report.proven,
        runner=report.runner,
        tasks=tuple(
            ProofTask(
                id=task,
                strength=found.strength,
                strength_reason=found.reason,
                fakes=found.fakes,
                refactor=found.refactor,
                checks=tuple(
                    ProofCheck(
                        id=line.check,
                        kind=line.kind,
                        classification=line.classification.value,
                        strength=line.strength,
                        guard=line.guard,
                        ok=line.ok,
                        exit_status=line.exit_status,
                        reason=line.reason,
                        seconds=line.seconds,
                        caution=_caution(line),
                        advice=line.advice,
                        structure=line.structure,
                        rejects=line.rejects,
                    )
                    for line in report.lines
                    if line.task == task
                ),
            )
            for task, found in report.tasks.items()
        ),
    )


def as_json(report: Report) -> str:
    data = document(report).model_dump(mode="json")
    if data["runner"] is None:
        del data["runner"]
    for task in data["tasks"]:
        if task["fakes"] is None:
            del task["fakes"]
        if not task["refactor"]:
            del task["refactor"]
        for check in task["checks"]:
            if check["structure"] is None:
                del check["structure"]
            if check["rejects"] is None:
                del check["rejects"]
    return json.dumps(data, indent=2)


def _reason(line: CheckLine) -> str:
    text = line.reason if line.advice is None else f"{line.reason}; next: {line.advice}"
    if line.rejects is None:
        return text
    return f"{text}; {line.rejects.summary}"


def as_table(report: Report) -> str:
    rows = [HEADERS] + [
        (
            line.task,
            line.check,
            line.kind,
            line.classification.value + ("*" if line.caution or line.evidence else ""),
            line.strength.value,
            "-" if line.exit_status is None else str(line.exit_status),
            f"{line.seconds:.1f}",
            _reason(line),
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
    notes = [f"* {line.check}: {line.caution}" for line in report.lines if line.caution]
    notes += [f"* {line.check}: {line.note}" for line in report.lines if line.note]
    notes += [f"* {note}" for note in evidence_notes(report)]
    notes += [f"* {note}" for note in fakes_notes(report)]
    weak = [
        f"! task {task} is weak: {found.reason}"
        for task, found in report.tasks.items()
        if found.strength is Strength.WEAK
    ]
    return "\n".join(
        [
            f"commit {report.commit}",
            *_runner(report),
            *text,
            *notes,
            *weak,
            *expectation_notes(report),
            "",
            *LEGEND,
            "",
            _verdict(report),
        ]
    )


def fakes_notes(report: Report) -> list[str]:
    """Why a task's checks were not tried against trivial wrong implementations, or not all of
    them. The JSON document carries the same text on the task."""
    return [f"{task}: {found.fakes}" for task, found in report.tasks.items() if found.fakes]


def evidence_notes(report: Report) -> list[str]:
    """The checks that passed on their exit status without a complete test report. Like the
    expectation notes, they are advice for the owner and are not in the JSON document."""
    return [
        f"evidence: {line.check}: its test report is incomplete, {line.evidence}"
        for line in report.lines
        if line.evidence is not None
    ]


def expectation_notes(report: Report) -> list[str]:
    """What each recognised runner is expected to run and any listed test its run did not show.
    These are advice for the owner and are not in the JSON document, which an older reader
    would refuse if it carried them."""
    return [
        f"expected: {note}"
        for line in report.lines
        if line.expectation is not None
        for note in line.expectation.notes(line.check)
    ]


def _runner(report: Report) -> list[str]:
    if report.runner == "container":
        return ["runner: container, the worker's image for each environment"]
    return [LOCAL_NOTE] if report.runner == "local" else []


def _verdict(report: Report) -> str:
    if not report.proven:
        return "not proven"
    lean = sum(1 for line in report.lines if line.classification is Kind.NOT_EXECUTED)
    if not lean:
        return "every check fails as a check"
    many = lean != 1
    unexecuted = (
        f"{lean} Lean {'checks were' if many else 'check was'} not executed and "
        f"{'their' if many else 'its'} structure is in order; the run is "
        f"{'their' if many else 'its'} real test"
    )
    if lean == len(report.lines):
        return unexecuted
    return f"every other check fails as a check; {unexecuted}"

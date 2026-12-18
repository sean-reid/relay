"""`relay-controller prove DIR --reference REF`: run every check of each code task, held-out ones
included, on the pinned commit with a known-good solution laid over, and say which reject it."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.mutate_reference import Reference
from relay_controller.prove_classify import Verdict, clipped
from relay_controller.prove_handoff import Handoff
from relay_controller.reference_step import rejection, verdicts_on
from relay_controller.vet_wrong import commands_of
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition

Say = Callable[[str], None]


@dataclass(frozen=True)
class RunLine:
    """One check of one task on one run: `passed`, the exit status and, when it did not pass,
    why."""

    task: str
    check: str
    run: int
    passed: bool
    status: int | None
    reason: str


@dataclass(frozen=True)
class CheckSummary:
    """One check of one task over the runs that reached it, and the runs that failed it."""

    task: str
    check: str
    runs: int
    failed: tuple[int, ...]
    status: int | None
    reason: str


@dataclass(frozen=True)
class ReferenceReport:
    seeds: int
    lines: tuple[RunLine, ...]
    reference: str

    @property
    def proven(self) -> bool:
        return all(line.passed for line in self.lines)

    @property
    def summaries(self) -> tuple[CheckSummary, ...]:
        return summarise(self.lines)


def summarise(lines: tuple[RunLine, ...]) -> tuple[CheckSummary, ...]:
    """Each check of each task once, in the order first run, with the runs that failed it."""
    order: dict[tuple[str, str], list[RunLine]] = {}
    for line in lines:
        order.setdefault((line.task, line.check), []).append(line)
    found = []
    for (task, check), runs in order.items():
        failed = [line for line in runs if not line.passed]
        last = failed[-1] if failed else runs[-1]
        found.append(
            CheckSummary(
                task,
                check,
                len(runs),
                tuple(line.run for line in failed),
                last.status,
                last.reason if failed else "",
            )
        )
    return tuple(found)


def _ran(task: str, check: CheckDefinition, run: int, verdict: Verdict | None) -> RunLine:
    failed = rejection(check, verdict)
    status = None if verdict is None else verdict.status
    return RunLine(
        task, check.id, run, failed is None, status, clipped(failed.reason) if failed else ""
    )


def prove_reference(
    handoff: Handoff,
    runner: CheckRunner,
    reference: Reference,
    scratch: Path,
    seeds: int,
    say: Say,
) -> ReferenceReport:
    """Run the command checks of each code task `seeds` times on the pinned commit with the
    reference laid over. A check shared by tasks runs once a run. The first check that rejects
    the reference ends the pass."""
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    lines: list[RunLine] = []
    for run in range(1, seeds + 1):
        seen: dict[str, RunLine] = {}
        for task in handoff.manifest.tasks:
            for item in commands_of(handoff, task):
                if item.id not in seen:
                    say(f"relay-controller: run {run} of {seeds}, task {task.id}, check {item.id}")
                    found = verdicts_on(
                        handoff,
                        workspace,
                        runner,
                        [item],
                        reference.files,
                        scratch,
                        f"reference-{run}-{item.id}",
                        f"reference/{run}/{item.id}",
                    ).get(item.id)
                    seen[item.id] = _ran(task.id, item, run, found)
                lines.append(replace(seen[item.id], task=task.id))
                if not lines[-1].passed:
                    return ReferenceReport(seeds, tuple(lines), reference.path)
    return ReferenceReport(seeds, tuple(lines), reference.path)


def as_table(report: ReferenceReport) -> str:
    rows = [("task", "check", "result", "exit status", "reason")]
    for item in report.summaries:
        if item.failed:
            result = f"FAILED on run {', '.join(map(str, item.failed))} of {report.seeds}"
        else:
            result = f"passed {item.runs}/{report.seeds}"
        status = "none" if item.status is None else str(item.status)
        rows.append((item.task, item.check, result, status, item.reason))
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    out = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=False))
        + "  "
        + row[4]
        for row in rows
    ]
    verdict = (
        "the reference passes every check"
        if report.proven
        else "the reference is rejected by a check, so the check or the reference is wrong"
    )
    return "\n".join([*(line.rstrip() for line in out), "", verdict])


def as_json(report: ReferenceReport) -> str:
    return json.dumps(
        {
            "reference": report.reference,
            "seeds": report.seeds,
            "proven": report.proven,
            "checks": [
                {
                    "task": item.task,
                    "check": item.check,
                    "runs": item.runs,
                    "failed_runs": list(item.failed),
                    "exit_status": item.status,
                    "reason": item.reason,
                }
                for item in report.summaries
            ],
        },
        indent=2,
    )

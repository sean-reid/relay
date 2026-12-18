"""`relay-controller prove DIR --reference REF`: run every check a worker would run on a task's
tree, held-out ones included, on the pinned commit with a known-good solution laid over, and say
which reject it."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.mutate_reference import Reference
from relay_controller.prove_classify import Verdict, clipped
from relay_controller.prove_handoff import Handoff
from relay_controller.reference_step import records_on, rejection, verdicts_on
from relay_controller.verify import touched_by
from relay_controller.workspace import Workspace
from relay_domain.acceptance import EXECUTABLE_ADAPTERS, CheckAdapter, CheckDefinition
from relay_domain.manifest import Task, TaskKind
from relay_domain.tasks import CheckRecord

Say = Callable[[str], None]
KINDS = frozenset({TaskKind.CODE, TaskKind.LEAN_PROOF})


@dataclass(frozen=True)
class RunLine:
    """One check of one task on one run: whether it passed, its exit status and, when it did not
    pass, why."""

    task: str
    check: str
    run: int
    passed: bool
    status: int | None
    reason: str


@dataclass(frozen=True)
class NotRun:
    task: str
    check: str
    reason: str


@dataclass(frozen=True)
class CheckSummary:
    task: str
    check: str
    runs: int
    passes: int
    status: int | None
    reason: str


@dataclass(frozen=True)
class ReferenceReport:
    runs: int
    lines: tuple[RunLine, ...]
    not_run: tuple[NotRun, ...]
    reference: str

    @property
    def proven(self) -> bool:
        return bool(self.lines) and all(line.passed for line in self.lines)

    @property
    def summaries(self) -> tuple[CheckSummary, ...]:
        return summarise(self.lines)


def summarise(lines: tuple[RunLine, ...]) -> tuple[CheckSummary, ...]:
    """Each check of each task once, in the order first run, with how many runs it passed and the
    exit status and reason of its last failure."""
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
                len(runs) - len(failed),
                last.status,
                last.reason if failed else "",
            )
        )
    return tuple(found)


def plan(handoff: Handoff) -> tuple[list[tuple[Task, CheckDefinition]], list[NotRun]]:
    """The checks of the handoff to run on a reference, and those that cannot be, with why."""
    wanted: list[tuple[Task, CheckDefinition]] = []
    left: list[NotRun] = []
    for task in handoff.manifest.tasks:
        for name in task.acceptance_checks:
            item = handoff.acceptance.check(name)
            if task.kind not in KINDS:
                left.append(NotRun(task.id, item.id, f"a {task.kind.value} task has no solution"))
            elif item.adapter not in EXECUTABLE_ADAPTERS:
                left.append(NotRun(task.id, item.id, f"{item.adapter.value} checks do not run"))
            else:
                wanted.append((task, item))
    ran = {item.id for _, item in wanted}
    return wanted, [item for item in left if item.check not in ran]


def _verdict_line(task: str, item: CheckDefinition, run: int, found: Verdict | None) -> RunLine:
    failed = rejection(item, found)
    status = None if found is None else found.status
    return RunLine(
        task, item.id, run, failed is None, status, clipped(failed.reason) if failed else ""
    )


def _record_line(task: str, item: CheckDefinition, run: int, found: CheckRecord | None) -> RunLine:
    if found is None:
        return RunLine(task, item.id, run, False, None, "the run did not conclude")
    passed = found.outcome.value == "passed"
    return RunLine(
        task, item.id, run, passed, found.exit_status, "" if passed else clipped(found.detail)
    )


def prove_reference(
    handoff: Handoff,
    runner: CheckRunner,
    reference: Reference,
    scratch: Path,
    runs: int,
    say: Say,
) -> ReferenceReport:
    """Run every check that can run, `runs` times, on the pinned commit with the reference laid
    over. Every check runs on every run; a check shared by tasks runs once a run."""
    wanted, left = plan(handoff)
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    lines: list[RunLine] = []
    for run in range(1, runs + 1):
        say(f"relay-controller: run {run} of {runs}")
        name, evidence = f"reference-{run}", f"reference/{run}"
        verdicts: dict[str, Verdict] = {}
        records: dict[str, CheckRecord] = {}
        done: set[str] = set()
        for task in handoff.manifest.tasks:
            items = [item for owner, item in wanted if owner is task and item.id not in done]
            done |= {item.id for item in items}
            touched = touched_by(task, list(reference.files))
            commands = [item for item in items if item.adapter is CheckAdapter.COMMAND]
            proofs = [item for item in items if item.adapter is not CheckAdapter.COMMAND]
            label = f"{name}-{task.id}"
            if commands:
                verdicts |= verdicts_on(
                    handoff,
                    workspace,
                    runner,
                    commands,
                    reference.files,
                    scratch,
                    label,
                    evidence,
                    touched,
                )
            if proofs:
                records |= records_on(
                    handoff,
                    workspace,
                    runner,
                    proofs,
                    reference.files,
                    scratch,
                    f"{label}-lean",
                    evidence,
                    touched,
                )
        for task, item in wanted:
            lines.append(
                _verdict_line(task.id, item, run, verdicts.get(item.id))
                if item.adapter is CheckAdapter.COMMAND
                else _record_line(task.id, item, run, records.get(item.id))
            )
    return ReferenceReport(runs, tuple(lines), tuple(left), reference.path)


def as_table(report: ReferenceReport) -> str:
    rows = [("task", "check", "result", "exit status", "reason")]
    for item in report.summaries:
        status = "none" if item.status is None else str(item.status)
        rows.append((item.task, item.check, f"{item.passes}/{item.runs}", status, item.reason))
    rows += [(item.task, item.check, "not run", "", item.reason) for item in report.not_run]
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    out = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=False))
        + "  "
        + row[4]
        for row in rows
    ]
    verdict = (
        f"the reference passes every check on all {report.runs} runs"
        if report.proven
        else "the reference does not pass every check on every run, so a check or the reference "
        "is wrong"
    )
    return "\n".join([*(line.rstrip() for line in out), "", verdict])


def as_json(report: ReferenceReport) -> str:
    return json.dumps(
        {
            "reference": report.reference,
            "runs": report.runs,
            "proven": report.proven,
            "checks": [
                {
                    "task": item.task,
                    "check": item.check,
                    "runs": item.runs,
                    "passes": item.passes,
                    "exit_status": item.status,
                    "reason": item.reason,
                }
                for item in report.summaries
            ],
            "not_run": [
                {"task": item.task, "check": item.check, "reason": item.reason}
                for item in report.not_run
            ],
        },
        indent=2,
    )

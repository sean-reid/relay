"""Run every check of a prepared handoff on its pinned commit and say how each one fails."""

import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL, CheckRunner, is_regular
from relay_controller.held_out import read_scanned
from relay_controller.lean_checks import trusted_file
from relay_controller.lean_steps import groups, shared_steps
from relay_controller.prove_classify import (
    NOT_RUNNABLE,
    Kind,
    Verdict,
    classify,
    clipped,
    nothing_runs,
)
from relay_controller.prove_handoff import Handoff
from relay_controller.prove_report import CheckLine, Report
from relay_controller.verify import checked
from relay_controller.workspace import Workspace
from relay_domain.acceptance import LEAN_ADAPTERS, CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.manifest import Task
from relay_domain.tasks import CheckRecord

_COMMENTS = re.compile(r"/-.*?-/|--[^\n]*", re.DOTALL)
_SORRY = re.compile(r"\bsorry\b")


class Recording:
    """Hands each check to `runner` and keeps what it reported and how long it took."""

    def __init__(self, runner: CheckRunner) -> None:
        self._runner = runner
        self.seen: dict[str, tuple[Executed, float]] = {}

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        started = time.monotonic()
        result = self._runner.execute(definition, tree, log)
        self.seen[definition.id] = (Executed(*result), time.monotonic() - started)
        return result


def _has_sorry(text: str) -> bool:
    return _SORRY.search(_COMMENTS.sub("", text)) is not None


def _read(tree: Path, relative: str) -> str | None:
    if not is_regular(tree, relative):
        return None
    try:
        return (tree / relative).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _structure(
    definitions: Sequence[CheckDefinition], tree: Path, handoff: Handoff
) -> dict[str, str]:
    """For each Lean check, `ok` when its proof file and the trusted statement both hold a
    `sorry`, else what is missing."""
    found: dict[str, str] = {}
    for group in groups(definitions):
        steps = shared_steps(group)
        trusted = None if steps is None else trusted_file(steps.challenge, handoff.held_out)
        problems = []
        proof = _read(tree, str(group[0].proof_file))
        if proof is None:
            problems.append(f"{group[0].proof_file} is not in the pinned commit")
        elif not _has_sorry(proof):
            problems.append(f"{group[0].proof_file} has no sorry")
        if steps is None:
            problems.append("no challenge check names the trusted statement")
        elif trusted is None:
            problems.append("the trusted statement file is missing or changed")
        elif not _has_sorry(trusted.read_text(encoding="utf-8", errors="replace")):
            problems.append("the trusted statement file has no sorry")
        found |= dict.fromkeys((item.id for item in group), "; ".join(problems) or "ok")
    return found


def _lean_line(task: Task, definition: CheckDefinition, structure: str) -> CheckLine:
    reason = clipped(f"structure: {structure}")
    return CheckLine(
        task.id,
        definition.id,
        definition.adapter.value,
        Kind.NOT_EXECUTED,
        None,
        reason,
        0.0,
        structure=structure,
    )


def _line(
    task: Task, definition: CheckDefinition, verdict: Verdict, seconds: float = 0.0
) -> CheckLine:
    return CheckLine(
        task.id,
        definition.id,
        definition.adapter.value,
        verdict.kind,
        verdict.status,
        verdict.reason,
        round(seconds, 2),
    )


def _output(records: Sequence[CheckRecord], logs: Path) -> dict[str, bytes]:
    return {
        record.check_id: read_scanned(logs / record.output) if record.output else b""
        for record in records
    }


def _prove_task(
    task: Task, handoff: Handoff, workspace: Workspace, runner: CheckRunner, logs: Path
) -> list[CheckLine]:
    definitions = [handoff.acceptance.check(check_id) for check_id in task.acceptance_checks]
    commands = [item for item in definitions if item.adapter is CheckAdapter.COMMAND]
    recording = Recording(runner)
    records = (
        checked(
            workspace,
            commands,
            handoff.commit,
            f"prove-{task.id}",
            logs,
            task.id,
            recording,
            handoff.held_out,
        )
        if commands
        else ()
    )
    by_id = {record.check_id: record for record in records}
    outputs = _output(records, logs)
    lean = [item for item in definitions if item.adapter in LEAN_ADAPTERS]
    structure: dict[str, str] = {}
    if lean:
        tree = workspace.export(handoff.commit, f"prove-{task.id}-proof")
        try:
            structure = _structure(lean, tree, handoff)
        finally:
            workspace.remove(tree)
    lines = []
    for item in definitions:
        if item.adapter in LEAN_ADAPTERS:
            lines.append(_lean_line(task, item, structure[item.id]))
        elif item.adapter in NOT_RUNNABLE:
            lines.append(_line(task, item, nothing_runs(item)))
        else:
            seen = recording.seen.get(item.id)
            verdict = classify(
                item,
                None if seen is None else seen[0],
                by_id[item.id].detail,
                outputs[item.id],
            )
            lines.append(_line(task, item, verdict, 0.0 if seen is None else seen[1]))
    return lines


def prove(handoff: Handoff, scratch: Path, runner: CheckRunner = LOCAL) -> Report:
    """Run each check of each task on the pinned commit. Everything is built under `scratch`."""
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    logs = scratch / "logs"
    report = Report(handoff.commit)
    for task in handoff.manifest.tasks:
        report.lines.extend(_prove_task(task, handoff, workspace, runner, logs))
    return report

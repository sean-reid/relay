"""Run every check of a prepared handoff on its pinned commit and say how each one fails."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.checks import LOCAL, CheckRunner, is_regular
from relay_controller.deps_source import CommitSource
from relay_controller.deps_types import Prepare
from relay_controller.held_out import read_scanned
from relay_controller.held_out_names import declared_names
from relay_controller.lean_checks import trusted_file, trusted_upstream
from relay_controller.lean_steps import groups, shared_steps
from relay_controller.prove_classify import (
    Kind,
    Verdict,
    classify,
    clipped,
)
from relay_controller.prove_expected import Listing, expectations
from relay_controller.prove_exposure import Exposure, exposure
from relay_controller.prove_fakes import Skipped, tried
from relay_controller.prove_handoff import Handoff
from relay_controller.prove_lean import NO_RUNNER, can_run, fit, run_proof
from relay_controller.prove_recording import Recording
from relay_controller.prove_report import CheckLine, Report, TaskLine
from relay_controller.prove_runner import command_environments
from relay_controller.prove_snapshot import prove_snapshot
from relay_controller.prove_strength import Facts, judge_task
from relay_controller.verify import checked
from relay_controller.workspace import Workspace
from relay_domain.acceptance import LEAN_ADAPTERS, CheckAdapter, CheckDefinition
from relay_domain.lean_imports import LIBRARY_ROOTS, HeaderError, header_imports
from relay_domain.lean_scan import has_live_sorry
from relay_domain.manifest import Task
from relay_domain.tasks import CheckRecord

EnvironmentProblem = Callable[[str], None]


def _read(tree: Path, relative: str) -> str | None:
    if not is_regular(tree, relative):
        return None
    try:
        return (tree / relative).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _import_problems(proof: str, challenge: CheckDefinition, source: str) -> list[str]:
    """What is wrong with the imports of `source`, the proof file at the pinned commit: a module
    that is neither a library of the image nor in the challenge's upstream list."""
    try:
        wanted = header_imports(source)
    except HeaderError as error:
        return [f"{proof} {error}"]
    listed = {item.module for item in challenge.upstream}
    return [
        f"{proof} imports {module}, which is not in the task's upstream list"
        for module in wanted
        if module.split(".")[0] not in LIBRARY_ROOTS and module not in listed
    ]


def _upstream_problems(challenge: CheckDefinition, tree: Path, handoff: Handoff) -> list[str]:
    problems = [
        f"the upstream file {item.path} is not in the pinned commit"
        for item in challenge.upstream
        if not is_regular(tree, item.path)
    ]
    if trusted_upstream(challenge, handoff.held_out) is None:
        problems.append("the trusted upstream files are missing or changed")
    return problems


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
        elif not has_live_sorry(proof):
            problems.append(f"{group[0].proof_file} has no sorry")
        if steps is None:
            problems.append("no challenge check names the trusted statement")
        elif trusted is None:
            problems.append("the trusted statement file is missing or changed")
        elif not has_live_sorry(trusted.read_text(encoding="utf-8", errors="replace")):
            problems.append("the trusted statement file has no sorry")
        if steps is not None:
            problems += _upstream_problems(steps.challenge, tree, handoff)
            if proof is not None:
                problems += _import_problems(str(group[0].proof_file), steps.challenge, proof)
        found |= dict.fromkeys((item.id for item in group), "; ".join(problems) or "ok")
    return found


def _lean_line(
    task: Task, definition: CheckDefinition, structure: str, sandbox: str | None = None
) -> CheckLine:
    if sandbox is None:
        reason = clipped(f"not executed, {NO_RUNNER}; structure: {structure}")
    else:
        head = clipped(
            f"not executed, an environment failure stopped a check, rerun prove; structure: {structure}"
        )
        reason = fit(f"{head}; ", sandbox, "")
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
        caution=verdict.caution,
        note=verdict.note,
    )


def _output(records: Sequence[CheckRecord], logs: Path) -> dict[str, bytes]:
    return {
        record.check_id: read_scanned(logs / record.output) if record.output else b""
        for record in records
    }


def _with_fakes(
    task: Task,
    handoff: Handoff,
    workspace: Workspace,
    runner: CheckRunner,
    logs: Path,
    lines: list[CheckLine],
    tracked: Collection[str],
) -> tuple[list[CheckLine], str | None]:
    """`lines`, each check that fails now with how it did against trivial wrong implementations
    of the task's writable files, and a note when the task's fakes were not tried or not all
    ran."""
    definitions = [handoff.acceptance.check(line.check) for line in lines]
    failing = [
        item
        for item, line in zip(definitions, lines, strict=True)
        if line.classification is Kind.FAILS
        and not item.regression_guard
        and item.adapter is CheckAdapter.COMMAND
    ]
    if not failing:
        return lines, "fakes skipped: no check of the task that fails now runs as a command"
    found = tried(
        workspace,
        handoff.commit,
        task,
        failing,
        definitions,
        sorted(tracked),
        handoff.held_out,
        runner,
        logs,
    )
    if isinstance(found, Skipped):
        return lines, found.reason
    unfinished = [
        f"{check} ran {rejects.total - rejects.not_run} of {rejects.total} fakes"
        for check, rejects in found.items()
        if rejects.not_run
    ]
    note = clipped(f"fakes not all run: {'; '.join(unfinished)}") if unfinished else None
    return [replace(line, rejects=found.get(line.check)) for line in lines], note


def _prove_task(
    task: Task,
    handoff: Handoff,
    workspace: Workspace,
    runner: CheckRunner,
    logs: Path,
    environment_problem: EnvironmentProblem,
) -> list[CheckLine]:
    definitions = [handoff.acceptance.check(check_id) for check_id in task.acceptance_checks]
    commands = [item for item in definitions if item.adapter is CheckAdapter.COMMAND]
    recording = Recording(runner)
    listing = Listing(recording, handoff.held_out)
    records = (
        checked(
            workspace,
            commands,
            handoff.commit,
            f"prove-{task.id}",
            logs,
            task.id,
            listing,
            handoff.held_out,
        )
        if commands
        else ()
    )
    by_id = {record.check_id: record for record in records}
    outputs = _output(records, logs)
    lean = [item for item in definitions if item.adapter in LEAN_ADAPTERS]
    structure: dict[str, str] = {}
    ran: dict[str, tuple[Verdict, float]] = {}
    sandbox: str | None = None
    if lean:
        tree = workspace.export(handoff.commit, f"prove-{task.id}-proof")
        try:
            structure = _structure(lean, tree, handoff)
        finally:
            workspace.remove(tree)
        if can_run(runner):
            ran, sandbox = run_proof(
                workspace,
                lean,
                handoff.commit,
                f"prove-{task.id}-lean",
                logs,
                task.id,
                runner,
                handoff.held_out,
            )
    expected = expectations(commands, listing, records, logs)
    lines = []
    for item in definitions:
        if item.adapter in LEAN_ADAPTERS and item.id in ran:
            found, seconds = ran[item.id]
            lines.append(replace(_line(task, item, found, seconds), structure=structure[item.id]))
        elif item.adapter in LEAN_ADAPTERS:
            lines.append(_lean_line(task, item, structure[item.id], sandbox))
        elif item.adapter is CheckAdapter.SNAPSHOT:
            found, seconds = prove_snapshot(
                task,
                item,
                workspace,
                handoff.commit,
                f"prove-{task.id}-{item.id}",
                runner,
                handoff.held_out,
            )
            if found.environment:
                environment_problem(
                    f"Check {item.id} could not run in {item.environment}: {found.reason}"
                )
            lines.append(_line(task, item, found, seconds))
        else:
            seen = recording.seen.get(item.id)
            verdict = classify(
                item,
                None if seen is None else seen[0],
                by_id[item.id].detail,
                outputs[item.id],
                by_id[item.id].outcome,
                declared_names(item, handoff.held_out.get(item.id, {})) is not None,
            )
            if verdict.environment:
                environment_problem(
                    f"Check {item.id} could not run in {item.environment}: {verdict.reason}"
                )
            line = _line(task, item, verdict, 0.0 if seen is None else seen[1])
            lines.append(
                replace(
                    line, expectation=expected.get(item.id), evidence=recording.notes.get(item.id)
                )
            )
    return lines


def _guard(item: CheckDefinition, line: CheckLine) -> bool:
    """Whether the check holds something that is true now: a declared guard, or a Lean check that
    passes, since the statement of a proof task stands while its proof is missing."""
    return item.regression_guard or (
        item.adapter in LEAN_ADAPTERS and line.classification is Kind.PASSES
    )


def _facts(
    task: Task, handoff: Handoff, item: CheckDefinition, line: CheckLine, tracked: Collection[str]
) -> Facts:
    proof = item.adapter in LEAN_ADAPTERS
    found = (
        Exposure(covered=True)
        if proof
        else exposure(task, item, handoff.acceptance.checks, handoff.held_out, tracked)
    )
    return Facts(
        line.classification,
        guard=_guard(item, line),
        structure_ok=line.structure == "ok",
        held_out=item.held_out is not None,
        proof=proof,
        covered=found.covered,
        exposed=found.exposed,
        unknown=found.unknown,
        caution=line.caution is not None,
        accepted=line.rejects.accepted if line.rejects else (),
        snapshot=item.adapter is CheckAdapter.SNAPSHOT,
    )


def _judged(
    task: Task,
    handoff: Handoff,
    lines: list[CheckLine],
    tracked: Collection[str],
    fakes: str | None = None,
) -> tuple[list[CheckLine], TaskLine]:
    """`lines` with their strength, guard flag and verdict set, and the task's weakest strength."""
    definitions = [handoff.acceptance.check(line.check) for line in lines]
    facts = [
        (line.check, _facts(task, handoff, item, line, tracked))
        for item, line in zip(definitions, lines, strict=True)
    ]
    judgements, strength, reason = judge_task(facts, task.refactor, task.change)
    judged = [
        replace(
            line,
            guard=_guard(item, line),
            strength=found.strength,
            ok=found.ok,
            advice=found.advice,
        )
        for item, line, found in zip(definitions, lines, judgements, strict=True)
    ]
    return judged, TaskLine(strength, reason, fakes, task.refactor)


def prove(
    handoff: Handoff,
    scratch: Path,
    runner: CheckRunner = LOCAL,
    dependencies: Prepare | None = None,
    fakes: bool = False,
    environment_problem: EnvironmentProblem = lambda _: None,
) -> Report:
    """Run each check of each task on the pinned commit. Everything is built under `scratch`.

    With `dependencies`, the lock the pinned commit holds is installed first, as a worker does
    before a run; a lock that cannot be used raises DependencyError. With `fakes`, each check that
    fails now is rerun against trivial wrong implementations of its task's writable files.
    `environment_problem` hears one line for each check that did not run because of the sandbox."""
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    if dependencies is None:
        return _prove(handoff, scratch, runner, workspace, fakes, environment_problem)
    names = command_environments(handoff)
    with dependencies(CommitSource(workspace, handoff.commit), names) as installed:
        bound = getattr(runner, "bound", None)
        return _prove(
            handoff,
            scratch,
            bound(installed) if installed and bound else runner,
            workspace,
            fakes,
            environment_problem,
        )


def _prove(
    handoff: Handoff,
    scratch: Path,
    runner: CheckRunner,
    workspace: Workspace,
    fakes: bool,
    environment_problem: EnvironmentProblem,
) -> Report:
    logs = scratch / "logs"
    report = Report(
        handoff.commit,
        handoff.acceptance_sha256,
        handoff.manifest_sha256,
        handoff.held_out_sha256,
        runner="container" if getattr(runner, "isolated", False) else "local",
    )
    tracked = frozenset(workspace.paths(handoff.commit))
    for task in handoff.manifest.tasks:
        proved = _prove_task(task, handoff, workspace, runner, logs, environment_problem)
        note = None
        if fakes:
            proved, note = _with_fakes(task, handoff, workspace, runner, logs, proved, tracked)
        lines, found = _judged(task, handoff, proved, tracked, note)
        report.lines.extend(lines)
        report.tasks[task.id] = found
    return report

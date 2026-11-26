"""The trusted verdict on a candidate: did it stay in scope, and did the approved checks pass."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.checks import run_checks
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.identifiers import may_write
from relay_domain.manifest import Task
from relay_domain.tasks import CheckRecord


@dataclass(frozen=True)
class Verdict:
    """Scope problems mean the checks were not run at all."""

    problems: tuple[str, ...] = ()
    checks: tuple[CheckRecord, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.problems and all_passed(self.checks)

    @property
    def refuted(self) -> bool:
        """The candidate itself is at fault, so another attempt may do better."""
        return bool(self.problems) or any(
            check.outcome is CheckOutcome.FAILED for check in self.checks
        )

    @property
    def summary(self) -> str:
        return "; ".join(self.problems) or describe(self.checks)


def all_passed(checks: Sequence[CheckRecord]) -> bool:
    return bool(checks) and all(check.outcome is CheckOutcome.PASSED for check in checks)


def describe(checks: Sequence[CheckRecord]) -> str:
    short = [
        f"{check.check_id} {check.outcome.value}" + (f" ({check.detail})" if check.detail else "")
        for check in checks
        if check.outcome is not CheckOutcome.PASSED
    ]
    return "; ".join(short) or "every check passed"


def scope_problems(workspace: Workspace, task: Task, base: str, candidate: str) -> list[str]:
    if not workspace.has_commit(candidate):
        return [f"the candidate commit {candidate} does not exist"]
    if not workspace.is_ancestor(base, candidate):
        return [f"the candidate {candidate} does not build on its base {base}"]
    return [
        f"{path} is outside the task's writable paths"
        for path in workspace.changed_paths(base, candidate)
        if not may_write(task.writable_paths, path)
    ]


def checked(
    workspace: Workspace,
    definitions: Sequence[CheckDefinition],
    commit: str,
    name: str,
    run_directory: Path,
    evidence: str,
) -> tuple[CheckRecord, ...]:
    """Run checks on a clean checkout of `commit`, made for this and removed after."""
    tree = workspace.checkout(commit, name)
    try:
        return run_checks(definitions, tree, commit, run_directory, evidence)
    finally:
        workspace.remove(tree)


def verify(
    workspace: Workspace,
    task: Task,
    base: str,
    candidate: str,
    definitions: Sequence[CheckDefinition],
    name: str,
    run_directory: Path,
    evidence: str,
) -> Verdict:
    problems = scope_problems(workspace, task, base, candidate)
    if problems:
        return Verdict(problems=tuple(problems))
    return Verdict(checks=checked(workspace, definitions, candidate, name, run_directory, evidence))

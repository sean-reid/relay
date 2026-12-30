"""The trusted verdict on a candidate: did it stay in scope, and did the approved checks pass."""

import contextlib
import posixpath
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from relay_controller.candidate_scan import CandidateScan, printable, scan_candidate
from relay_controller.check_result import is_handoff_error
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.environments import ENVIRONMENTS
from relay_controller.held_out import HeldOutFiles, held_paths
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_reuse import Reuse
from relay_controller.sandbox_tree import discarded
from relay_controller.workspace import Workspace
from relay_domain.acceptance import RUNS_ARGV, CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.identifiers import glob_covers, globs_overlap, is_reserved, may_write
from relay_domain.manifest import Task
from relay_domain.tasks import CheckRecord
from relay_store.gitio import GitError


@dataclass(frozen=True)
class Verdict:
    """Scope problems mean the checks were not run at all. `satisfied_earlier` marks a candidate
    that changes no file and passed every check, which earlier work had already made pass."""

    problems: tuple[str, ...] = ()
    checks: tuple[CheckRecord, ...] = ()
    satisfied_earlier: bool = False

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
    def transient(self) -> bool:
        """A scan killed by a signal gave no verdict, and a rerun may: nothing else is wrong."""
        return (
            not self.refuted
            and any(check.outcome is CheckOutcome.INCONCLUSIVE for check in self.checks)
            and not any(check.outcome is CheckOutcome.ENVIRONMENT_ERROR for check in self.checks)
        )

    @property
    def base_cut(self) -> bool:
        """A snapshot check gave no verdict because its run on the base tree timed out or was
        killed, by a signal or its memory limit, or the candidate's own run was killed by a signal that is not its fault, and a
        rerun may: the cause lies in the machine and not in the candidate."""
        return self.transient and any(
            check.adapter is CheckAdapter.SNAPSHOT and check.outcome is CheckOutcome.INCONCLUSIVE
            for check in self.checks
        )

    @property
    def handoff_error(self) -> bool:
        """A check could not judge the candidate because the handoff itself is wrong, which no
        attempt can change."""
        return any(
            check.outcome is CheckOutcome.ENVIRONMENT_ERROR and is_handoff_error(check.detail)
            for check in self.checks
        )

    @property
    def summary(self) -> str:
        return "; ".join(self.problems) or describe(self.checks)


def all_passed(checks: Sequence[CheckRecord]) -> bool:
    return bool(checks) and all(check.outcome is CheckOutcome.PASSED for check in checks)


def _short(check: CheckRecord) -> str:
    if check.held_out:
        return check.detail
    return f"{check.check_id} {check.outcome.value}" + (
        f" ({check.detail})" if check.detail else ""
    )


def describe(checks: Sequence[CheckRecord]) -> str:
    short = [_short(check) for check in checks if check.outcome is not CheckOutcome.PASSED]
    return "; ".join(short) or "every check passed"


NO_CHANGE = "the attempt changed no file"
REGULAR_MODES = ("100644", "100755")
KINDS = {"120000": "a symlink", "160000": "a gitlink"}


def protected_problems(paths: Sequence[str], definitions: Sequence[CheckDefinition]) -> list[str]:
    return [
        f"{printable(path)} is protected by check {definition.id}"
        for path in paths
        for definition in definitions
        if any(glob_covers(pattern, path) for pattern in definition.protected_paths)
    ]


def protected_reach(
    task: Task, definitions: Sequence[CheckDefinition], held_out: HeldOutFiles
) -> tuple[str, ...]:
    """The protected paths of the run's checks that a path the task may write can match, which the
    worker is told so that an attempt touching one is not wasted. A check that holds files out
    tells nothing, and neither does a pattern that can match a path a held-out file lands at, so
    an attempt that touches such a path can be refused without warning."""
    landed = [landing for files in held_out.values() for landing in files]
    return tuple(
        sorted(
            {
                pattern
                for item in definitions
                if item.held_out is None
                for pattern in item.protected_paths
                if any(globs_overlap(pattern, path) for path in task.writable_paths)
                and not any(globs_overlap(pattern, path) for path in landed)
            }
        )
    )


def held_out_problems(paths: Sequence[str], held_out: HeldOutFiles) -> list[str]:
    """One fixed line per check whose held-out path the candidate touched, naming no path."""
    touched = {check_id for path in paths for check_id in held_paths(held_out, path)}
    return [
        f"a path held out by check {check_id} may not be changed" for check_id in sorted(touched)
    ]


def record_held_out_paths(
    paths: Sequence[str], held_out: HeldOutFiles, directory: Path, evidence: str
) -> None:
    """Which touched paths are held out, for the owner: the problem text does not say."""
    lines = [
        f"{printable(path)} is held out by check {check_id}\n"
        for path in paths
        for check_id in held_paths(held_out, path)
    ]
    if lines:
        target = directory / evidence / "held-out-paths.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(lines), encoding="utf-8")


def reserved_problems(paths: Sequence[str]) -> list[str]:
    return [
        f"{printable(path)} is reserved: no candidate may change it"
        for path in paths
        if is_reserved(path)
    ]


def discarded_problems(environments: Iterable[str], paths: Sequence[str]) -> list[str]:
    """A line for each path an environment of the task throws away at the end of an attempt, which
    no candidate may commit."""
    patterns = sorted(
        {
            pattern
            for name in environments
            if name in ENVIRONMENTS
            for pattern in ENVIRONMENTS[name].discard
        }
    )
    return [
        f"{printable(path)} is a path the sandbox discards, so no candidate may commit it"
        for path in paths
        if patterns and discarded(patterns, path)
    ]


def task_environments(task: Task, definitions: Sequence[CheckDefinition]) -> set[str]:
    """The environment of the task and of each of its acceptance checks in `definitions`."""
    return {task.environment} | {
        item.environment for item in definitions if item.id in task.acceptance_checks
    }


def scope_problems(
    workspace: Workspace,
    task: Task,
    base: str,
    candidate: str,
    protecting: Sequence[CheckDefinition],
    held_out: HeldOutFiles | None = None,
) -> list[str]:
    if not workspace.has_commit(candidate):
        return [f"the candidate commit {candidate} does not exist"]
    if not workspace.is_ancestor(base, candidate):
        return [f"the candidate {candidate} does not build on its base {base}"]
    problems: list[str] = []
    changes = workspace.changes(base, candidate)
    if not changes:
        return [NO_CHANGE]
    for change in changes:
        if not may_write(task.writable_paths, change.path):
            problems.append(f"{printable(change.path)} is outside the task's writable paths")
        if not change.deleted and change.mode not in REGULAR_MODES:
            kind = KINDS.get(change.mode, f"mode {change.mode}")
            problems.append(f"{printable(change.path)} is {kind}, not a regular file")
    paths = [change.path for change in changes]
    return (
        problems
        + reserved_problems(paths)
        + discarded_problems(task_environments(task, protecting), paths)
        + protected_problems(paths, protecting)
        + held_out_problems(paths, held_out or {})
    )


def checked(
    workspace: Workspace,
    definitions: Sequence[CheckDefinition],
    commit: str,
    name: str,
    run_directory: Path,
    evidence: str,
    runner: CheckRunner = LOCAL,
    held_out: HeldOutFiles | None = None,
    candidate_programs: frozenset[str] = frozenset(),
    owners: Mapping[str, str] | None = None,
    candidate_setups: frozenset[str] = frozenset(),
    reuse: Reuse | None = None,
    overlay: Callable[[Path], None] | None = None,
    touched: tuple[str, ...] | None = None,
    base: str | None = None,
) -> tuple[CheckRecord, ...]:
    """Run checks on an export of `commit` with no repository in it, removed after. `overlay`
    changes the export before any check runs. `touched` is the paths
    the attempt changed that its task may write, which a Lean check judges flagged sources by.
    A snapshot check compares with an export of `base`, by default `commit` before `overlay`."""
    tree = workspace.export(commit, name)
    base_tree = None
    try:
        if any(item.adapter is CheckAdapter.SNAPSHOT for item in definitions):
            same = base in (None, commit) and overlay is None
            base_tree = tree if same else workspace.export(base or commit, f"{name}-base")
        if overlay is not None:
            overlay(tree)
        return run_all_checks(
            definitions,
            tree,
            commit,
            run_directory,
            evidence,
            runner,
            held_out,
            candidate_programs,
            owners,
            candidate_setups,
            reuse,
            touched,
            base_tree,
        )
    finally:
        workspace.remove(tree)
        if base_tree is not None and base_tree != tree:
            workspace.remove(base_tree)


def candidate_programs(
    task: Task,
    definitions: Sequence[CheckDefinition],
    protecting: Sequence[CheckDefinition],
    held_out: HeldOutFiles,
) -> frozenset[str]:
    """The checks whose program is a path in the tree that only this task's candidate controls.

    That is a path the task may write that no check protects and no check holds out; anything
    else is the handoff's to provide, and a program missing there is not the candidate's fault.
    """
    protected = [pattern for item in protecting for pattern in item.protected_paths]
    found: set[str] = set()
    for item in definitions:
        command = item.adapter in RUNS_ARGV and item.held_out is None
        path = tree_path(item.argv[0]) if command and item.argv else None
        if (
            path is not None
            and may_write(task.writable_paths, path)
            and not is_reserved(path)
            and not any(glob_covers(pattern, path) for pattern in protected)
            and not held_paths(held_out, path)
        ):
            found.add(item.id)
    return frozenset(found)


def candidate_setups(
    definitions: Sequence[CheckDefinition], changed: Sequence[str]
) -> frozenset[str]:
    """The checks whose environment's setup reads a path the candidate changed.

    A setup that fails for one of these is the candidate's failure; for any other check the
    setup read only what the handoff provided, so the failure is the environment's.
    """
    found: set[str] = set()
    for item in definitions:
        reads = (
            ENVIRONMENTS[item.environment].setup_reads if item.environment in ENVIRONMENTS else ()
        )
        if any(glob_covers(pattern, path) for pattern in reads for path in changed):
            found.add(item.id)
    return frozenset(found)


def touched_by(task: Task, changed: Sequence[str]) -> tuple[str, ...]:
    """The paths among `changed` that `task` may write."""
    return tuple(path for path in changed if may_write(task.writable_paths, path))


def tree_path(program: str) -> str | None:
    """`program` as a path inside the tree, or None when the shell would look it up elsewhere."""
    if "/" not in program or program.startswith("/"):
        return None
    path = posixpath.normpath(program)
    return None if path == ".." or path.startswith("../") else path


def verify(
    workspace: Workspace,
    task: Task,
    base: str,
    candidate: str,
    definitions: Sequence[CheckDefinition],
    name: str,
    run_directory: Path,
    evidence: str,
    protecting: Sequence[CheckDefinition],
    runner: CheckRunner = LOCAL,
    scan: CandidateScan | None = None,
    held_out: HeldOutFiles | None = None,
    failing_at_source: frozenset[str] = frozenset(),
) -> Verdict:
    """`failing_at_source` is the task's checks that failed on the run's source commit. A candidate
    that changes no file is checked anyway, and counts as done by earlier work only if every check
    passes; otherwise it is refused as an empty attempt."""
    problems = scope_problems(workspace, task, base, candidate, protecting, held_out)
    if problems == [NO_CHANGE] and failing_at_source & set(task.acceptance_checks):
        unchanged = Verdict(
            checks=checked(
                workspace,
                definitions,
                candidate,
                name,
                run_directory,
                evidence,
                runner,
                held_out,
                candidate_programs(task, definitions, protecting, held_out or {}),
                touched=(),
                base=base,
            )
        )
        if unchanged.passed:
            return replace(unchanged, satisfied_earlier=True)
    if problems:
        if held_out:
            with contextlib.suppress(GitError):
                record_held_out_paths(
                    workspace.changed_paths(base, candidate), held_out, run_directory, evidence
                )
        return Verdict(problems=tuple(problems))
    changed = [change.path for change in workspace.changes(base, candidate)]
    scanned: tuple[CheckRecord, ...] = ()
    if scan is not None:
        record = scan_candidate(workspace, scan, base, candidate, run_directory, evidence)
        if record.outcome is not CheckOutcome.PASSED:
            return Verdict(checks=(record,))
        scanned = (record,)
    return Verdict(
        checks=scanned
        + checked(
            workspace,
            definitions,
            candidate,
            name,
            run_directory,
            evidence,
            runner,
            held_out,
            candidate_programs(task, definitions, protecting, held_out or {}),
            candidate_setups=candidate_setups(definitions, changed),
            touched=touched_by(task, changed),
            base=base,
        )
    )

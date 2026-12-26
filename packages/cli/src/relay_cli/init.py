"""Write a handoff directory from a spec. Derives what it can, validates with prepare's checks."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import yaml

from relay_cli.authoring import record_init
from relay_cli.held_out import held_out_problems
from relay_cli.init_browsers import browser_problems
from relay_cli.init_closes import closing_issues
from relay_cli.init_files import (
    DEPENDENCY_PATHS,
    FOREIGN_LOCKS,
    default_protected,
    go_protected,
    head_paths,
    held_out_files,
    inside,
    install_scripts,
    lean_protected,
    looks_python,
    opened_paths,
    ops_protected,
    rust_lock,
    rust_protected,
    tofu_protected,
    tracked_file,
    typescript_inputs_missing,
    typescript_protected,
    vendors_crates_io,
    without_dependency_files,
)
from relay_cli.init_installs import change_notes, install_warnings
from relay_cli.init_lean import (
    held_dir,
    proof_checks,
    proof_statement,
    trusted_file,
    trusted_target,
    upstream_files,
)
from relay_cli.init_pins import pin_findings
from relay_cli.init_pytest import PytestReach
from relay_cli.init_rust import manifest_protected
from relay_cli.init_snapshot import snapshot_problems, snapshot_protected
from relay_cli.init_spec import (
    CODE_ROUTES,
    ESCALATION_MAX_ATTEMPTS,
    HandoffSpec,
    TaskSpec,
    check_environment,
    read_spec,
    route_policy,
    task_environment,
)
from relay_cli.init_writing import Plan, document_checks, document_plans
from relay_cli.prepare import Prepared, check_bundle, list_files, load_manifest
from relay_cli.repository import origin_url, repository_name
from relay_cli.source import Capture, looks_secret
from relay_controller.evidence_pytest_config import overrides, reading
from relay_domain.acceptance import CheckAdapter, certainly_covers
from relay_domain.bundle import BRIEF_FILE, DECISIONS_FILE, RUN_FILE
from relay_domain.environments import GO, LEAN_ENVIRONMENTS, NODE_ENVIRONMENTS, OPS, RUST, TOFU
from relay_domain.held_out import held_out_prefixes
from relay_domain.identifiers import fold, glob_covers, glob_matches, globs_overlap, may_write
from relay_domain.loading import load_yaml
from relay_domain.manifest import PROJECT_PROFILE, Budget, Execution, TaskKind
from relay_domain.money import format_usd
from relay_domain.worksource import paper_file
from relay_store.gitio import GitError, git, text

ACCEPTANCE_FILE = "acceptance.json"
CONTEXT_FILE = "context.json"
WRITTEN = (RUN_FILE, ACCEPTANCE_FILE, CONTEXT_FILE, BRIEF_FILE, DECISIONS_FILE)
INSTALL_ORDER = (BRIEF_FILE, DECISIONS_FILE, CONTEXT_FILE, ACCEPTANCE_FILE, RUN_FILE)
RESERVE_SHARE = Decimal("0.20")
COMPUTE_USD = Decimal("0.50")
OTHER_USD = Decimal("0.50")
RUN_MARGIN_USD = Decimal("1.00")
CENT = Decimal("0.01")


@dataclass
class Initialized:
    directory: Path
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    written: bool = False
    ceiling: str | None = None


def budget_block(budgets: list[Decimal]) -> dict[str, str]:
    """The run budget for task budgets: a 20 percent verification reserve, rounded to the cent."""
    tasks = sum(budgets, Decimal(0))
    reserve = (tasks * RESERVE_SHARE).quantize(CENT, rounding=ROUND_HALF_UP)
    model = tasks + reserve
    return {
        "total_usd": format_usd(model + COMPUTE_USD + OTHER_USD + RUN_MARGIN_USD),
        "model_usd": format_usd(model),
        "compute_usd": format_usd(COMPUTE_USD),
        "other_usd": format_usd(OTHER_USD),
        "verification_model_reserve_usd": format_usd(reserve),
    }


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:63].strip("-")


def _ancestors(task: TaskSpec, by_id: dict[str, TaskSpec]) -> set[str]:
    found: set[str] = set()
    pending = list(task.depends_on)
    while pending:
        name = pending.pop()
        if name in found or name not in by_id:
            continue
        found.add(name)
        pending += by_id[name].depends_on
    return found


def _segments_meet(first: str, second: str) -> bool:
    if first == "**" or second == "**":
        return True
    wild = [part for part in (first, second) if "*" in part or "?" in part]
    if len(wild) == 2:
        return True
    if not wild:
        return first == second
    return glob_matches(wild[0], second if wild[0] == first else first)


def paths_overlap(first: str, second: str) -> bool:
    """Whether two writable patterns can reach the same file; a directory reaches what is under it."""
    for left, right in zip(fold(first).split("/"), fold(second).split("/"), strict=False):
        if not _segments_meet(left, right):
            return False
        if left == "**" or right == "**":
            return True
    return True


def overlap_problems(tasks: tuple[TaskSpec, ...]) -> list[str]:
    """Tasks that do not depend on one another yet may write the same files."""
    by_id = {task.id: task for task in tasks}
    problems: list[str] = []
    for index, first in enumerate(tasks):
        for second in tasks[index + 1 :]:
            if second.id in _ancestors(first, by_id) or first.id in _ancestors(second, by_id):
                continue
            for left in first.writable:
                for right in second.writable:
                    if paths_overlap(left, right):
                        problems.append(
                            f"tasks {first.id} and {second.id} do not depend on each other "
                            f"but may both write {left} and {right}"
                        )
    return problems


def shared_path_warnings(tasks: tuple[TaskSpec, ...]) -> list[str]:
    """A line for each pair of dependent code tasks whose writable paths overlap: the later one may
    find its work already done and have nothing to change."""
    by_id = {task.id: task for task in tasks}
    code = [task for task in tasks if task.kind is TaskKind.CODE]
    warnings: list[str] = []
    for index, first in enumerate(code):
        for second in code[index + 1 :]:
            if not (second.id in _ancestors(first, by_id) or first.id in _ancestors(second, by_id)):
                continue
            shared = next(
                (
                    right if "*" in left and "*" not in right else left
                    for left in first.writable
                    for right in second.writable
                    if paths_overlap(left, right)
                ),
                None,
            )
            if shared is not None:
                warnings.append(
                    f"tasks {first.id} and {second.id} may both write {shared}, so one may find "
                    "its work already done; an attempt that changes no file is accepted only when "
                    "the task's checks fail at the source commit and pass now"
                )
    return warnings


def _branch(repo: Path) -> str | None:
    found = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    return found.stdout.decode(errors="replace").strip() or None


def _context(repo: Path, spec: HandoffSpec) -> tuple[dict[str, list[dict[str, str]]], list[str]]:
    entries: dict[str, list[dict[str, str]]] = {task.id: [] for task in spec.tasks}
    problems: list[str] = []
    for task in spec.tasks:
        for path in task.context:
            if looks_secret(path):
                problems.append(f"task {task.id}: {path} looks like a secret, not context")
                continue
            blob = tracked_file(repo, path)
            if blob is None:
                problems.append(f"task {task.id}: context path {path} does not exist at HEAD")
                continue
            entries[task.id].append({"path": path, "sha256": hashlib.sha256(blob).hexdigest()})
    return entries, problems


def _version(spec: HandoffSpec, closed: tuple[int, ...]) -> str:
    if any(task.change for task in spec.tasks):
        return "1.5"
    if spec.breaker is not None:
        return "1.4"
    if spec.answer_default_hours is not None:
        return "1.3"
    if spec.source or closed:
        return "1.2"
    return "1.1" if any(task.refactor or task.may_split for task in spec.tasks) else "1.0"


def _manifest(
    spec: HandoffSpec,
    repository: str,
    commit: str,
    branch: str,
    project: str,
    closed: tuple[int, ...],
) -> dict[str, Any]:
    tasks = []
    for task in spec.tasks:
        item: dict[str, Any] = {"id": task.id, "kind": task.kind.value}
        if task.depends_on:
            item["depends_on"] = list(task.depends_on)
        item |= {
            "environment": task_environment(task),
            "goal": task.goal_text,
            "writable_paths": list(task.writable),
            "model_budget_usd": format_usd(task.budget),
            "route_policy": route_policy(task.kind, task.tier),
        }
        if task.kind is TaskKind.LEAN_PROOF:
            item["trusted_target"] = trusted_target(task)
        item["acceptance_checks"] = list(task.check_ids)
        if task.refactor:
            item["refactor"] = True
        if task.change:
            item["change"] = True
        if task.may_split:
            item["may_split"] = True
        tasks.append(item)
    execution: dict[str, Any] = {"max_parallel_tasks": 1}
    if spec.deadline_hours is not None:
        execution["deadline_hours"] = spec.deadline_hours
    else:
        execution["deadline_hours"] = Execution.model_fields["deadline_hours"].default
    if spec.answer_default_hours is not None:
        execution["answer_default_hours"] = spec.answer_default_hours
    budget = budget_block([task.budget for task in spec.tasks])
    if spec.escalate_to is not None:
        execution["escalation"] = {
            "to": CODE_ROUTES[spec.escalate_to],
            "task_budget_usd": format_usd(spec.escalation_budget),
            "max_attempts": spec.escalation_max_attempts or ESCALATION_MAX_ATTEMPTS,
        }
        budget["escalation_model_usd"] = format_usd(spec.escalation_pool)
    if (breaker := spec.breaker_budget) is not None:
        budget["breaker_model_usd"] = format_usd(breaker)
    pull_text = {
        name: value
        for name, value in (
            ("pull_title", spec.pull_title),
            ("pull_description", spec.pull_description),
        )
        if value is not None
    }
    return {
        "schema_version": _version(spec, closed),
        "project_id": project,
        "source": {"repository": repository, "commit": commit, "target_branch": branch},
        "brief": BRIEF_FILE,
        "context": CONTEXT_FILE,
        **pull_text,
        **({"work_source": spec.source} if spec.source else {}),
        **({"closes": list(closed)} if closed else {}),
        **({"carry": dict(spec.carry)} if spec.carry else {}),
        "policy": {
            "project_profile": PROJECT_PROFILE,
            "autonomy": "routine_choices",
            "publication": spec.publication.value,
            "scope_changes": "ask_owner",
            "theorem_meaning_changes": "ask_owner",
        },
        "budget": budget,
        "execution": execution,
        "tasks": tasks,
        "acceptance": {
            "checks_manifest": ACCEPTANCE_FILE,
            "require_all_tasks": True,
            "require_integrated_candidate_checks": True,
            "require_complete_audit": True,
        },
    }


def _protection(
    spec: HandoffSpec, repo: Path, warnings: list[str], problems: list[str]
) -> dict[str, tuple[str, ...]]:
    """The protected paths of each command check: the spec's, else the defaults the commit supports.
    A task whose every writable path a default covers is a problem, since each attempt would be
    refused."""
    paths = head_paths(repo)
    found: dict[str, tuple[str, ...]] = {}
    creating: dict[str, tuple[str, ...]] = {}
    soft: dict[str, set[str]] = {}
    for check in spec.checks:
        problems += _replaced_variables(check.id, check.argv)
        if check.protected_paths is not None:
            found[check.id] = check.protected_paths
            problems += _held_closed(spec, check.id, check.protected_paths)
            continue
        language = check_environment(spec, check.id)
        left_out: list[str] = []
        notes: list[str] = []
        derived: tuple[str, ...] = ()
        python = False
        if language == GO:
            found[check.id] = go_protected(paths)
        elif language == RUST:
            defaults = rust_protected(paths, left_out)
            derived = manifest_protected(repo, paths, left_out, notes, defaults)
            found[check.id] = (*defaults, *derived)
        elif language in NODE_ENVIRONMENTS:
            found[check.id] = typescript_protected(paths)
        elif language == OPS:
            found[check.id] = ops_protected(paths)
        elif language == TOFU:
            found[check.id] = tofu_protected()
        elif language in LEAN_ENVIRONMENTS:
            found[check.id] = lean_protected()
        elif check.held_out is not None or looks_python(paths):
            root = str(repo.resolve())
            found[check.id] = default_protected(paths, left_out, check.argv, root)
            python = True
            reach = PytestReach(paths, check.argv, root)
            if not reach.real:
                bare = default_protected(paths, None, check.argv, root, False)
                soft[check.id] = set(found[check.id]) - set(bare)
            warnings += _doctest_imports(spec, check.id, reach)
        if check.kind == "snapshot":
            found[check.id] = (*found.get(check.id, ()), *snapshot_protected(check, left_out))
        warnings += _opened_locks(spec, check.id, found, problems)
        if found.get(check.id):
            warnings += _left_unprotected(spec, check.id, found, derived)
            used = ", ".join(found[check.id])
            warnings.append(f"check {check.id} gave no protected_paths, so init used {used}")
            warnings += [
                f"check {check.id}: {path} is left out of the default protected paths because "
                "its name cannot stand as a pattern; list it in protected_paths to protect it"
                for path in left_out
            ]
            warnings += [f"check {check.id}: {note}" for note in notes]
            refusing = tuple(p for p in found[check.id] if p not in soft.get(check.id, ()))
            warnings += _blocked(spec, check.id, found[check.id], refusing)
            if python:
                creating[check.id] = found[check.id]
            problems += _unwritable(spec, check.id, refusing)
    warnings += _could_add(spec, creating)
    return found


def _replaced_variables(check_id: str, argv: tuple[str, ...]) -> list[str]:
    """A problem for each way a pytest check replaces the variables relay sets to load its pytest
    plugin: the plugin then never loads, so the check could never pass."""
    if reading(argv) is None:
        return []
    return [
        f"check {check_id} {what}, which removes the variables relay sets to load its pytest "
        "plugin, so the check could never pass; use the pytest configuration instead"
        for what in overrides(argv)
    ]


def _held_closed(spec: HandoffSpec, check_id: str, protected: tuple[str, ...]) -> list[str]:
    """A problem for each task that changes dependencies and whose check's own protected_paths
    cover a lock file or manifest it may write: every attempt would be refused."""
    return [
        f"task {task.id} changes dependencies and may write {path}, but the protected_paths of "
        f"check {check_id} cover it, so every attempt would be refused; leave it out of them"
        for task in spec.tasks
        if task.dependencies == "change" and check_id in task.check_ids
        for path in DEPENDENCY_PATHS
        if may_write(task.writable, path) and any(glob_covers(p, path) for p in protected)
    ]


def _opened_locks(
    spec: HandoffSpec,
    check_id: str,
    found: dict[str, tuple[str, ...]],
    problems: list[str],
) -> list[str]:
    """Take the lock files and manifests out of a check's default protected paths when a task that
    changes dependencies uses it. A task that does not change them and may write one of them is a
    problem, since the check would no longer stop it; one that cannot reach them is a warning."""
    users = [task for task in spec.tasks if check_id in task.check_ids]
    if check_id not in found or not any(task.dependencies == "change" for task in users):
        return []
    before = found[check_id]
    found[check_id] = without_dependency_files(before)
    opened = opened_paths(before, found[check_id])
    others = [task for task in users if task.dependencies != "change"]
    for task in others:
        reach = [path for path in opened if may_write(task.writable, path)]
        if reach:
            problems.append(
                f"task {task.id} may write {', '.join(reach)}, which check {check_id} stops "
                "protecting because a task of it changes dependencies; give the tasks separate "
                "checks, or narrow its writable_paths"
            )
    if not others:
        return []
    return [
        f"check {check_id} no longer protects the lock files and manifests, and task "
        f"{', '.join(task.id for task in others)} uses it too, though it cannot write them"
    ]


def _vendoring(spec: HandoffSpec, repo: Path) -> list[str]:
    """A warning for each Rust task when the commit gives cargo no vendored source to read and
    relay has no usable Cargo.lock to install the crates from."""
    if vendors_crates_io(repo):
        return []
    lock = rust_lock(repo)
    if lock == "":
        return []
    where = (
        "has no Cargo.lock" if lock is None else f"has a Cargo.lock relay cannot install: {lock}"
    )
    return [
        f"task {task.id} runs in rust@1.100, but .cargo/config.toml at the pinned commit does not "
        f"replace crates-io with a vendor directory and the commit {where}, so cargo cannot find a "
        "dependency offline and the worker cannot add either"
        for task in spec.tasks
        if task.language == "rust"
    ]


def _link_targets(repo: Path) -> list[str]:
    """The directories package-lock.json links into node_modules instead of installing."""
    text = tracked_file(repo, "package-lock.json")
    try:
        packages = json.loads(text or b"{}").get("packages", {})
        return sorted(
            {
                item["resolved"]
                for item in packages.values()
                if item.get("link") is True and isinstance(item.get("resolved"), str)
            }
        )
    except (ValueError, AttributeError, TypeError, RecursionError):
        return []


def _links(spec: HandoffSpec, repo: Path, protection: dict[str, tuple[str, ...]]) -> list[str]:
    """A warning for each linked directory a TypeScript task may write that none of its checks
    protect: its package.json and its code are then the task's to change."""
    found = []
    for task in spec.tasks:
        if task.language != "typescript":
            continue
        pinned = [
            pattern for check_id in task.check_ids for pattern in protection.get(check_id, ())
        ]
        for target in _link_targets(repo):
            inside = f"{target}/index.js"
            if may_write(task.writable, inside) and not any(
                glob_covers(pattern, inside) for pattern in pinned
            ):
                found.append(
                    f"task {task.id} may write {target}, which package-lock.json links into "
                    "node_modules, and no protected path of its checks covers it"
                )
    return found


def _packages(spec: HandoffSpec, repo: Path) -> list[str]:
    """A warning for each TypeScript task when the commit lacks the lockfile its packages are
    installed from, and one when a locked package has an install script that will not run."""
    paths = head_paths(repo)
    missing = typescript_inputs_missing(paths)
    foreign = next((name for name in FOREIGN_LOCKS if name in paths), "")
    why = (
        f"; {foreign} is committed, but relay installs only from package-lock.json or "
        "npm-shrinkwrap.json"
        if foreign and missing
        else ""
    )
    scripts = install_scripts(repo)
    found = []
    for task in spec.tasks:
        if task.language != "typescript":
            continue
        if missing:
            found.append(
                f"task {task.id} runs in {task_environment(task)}, but the pinned commit lacks "
                f"{' and '.join(missing)}, so its dependencies are not installed and the worker "
                f"cannot add them{why}"
            )
        if scripts:
            names = ", ".join(scripts[:8]) + (" and more" if len(scripts) > 8 else "")
            found.append(
                f"task {task.id} runs in {task_environment(task)}, and the lock lists {names}: "
                "its install script won't run"
            )
    return found


def _covered(pin: str, pattern: str) -> bool:
    """Whether the protected path `pin` covers every path the writable `pattern` can name, or a
    literal one it names."""
    return certainly_covers(pin, pattern) or (
        not any(char in pattern for char in "*?") and glob_covers(pin, pattern)
    )


def _change(check_id: str) -> str:
    return (
        f"give check {check_id} protected_paths in the spec, without the paths the task must "
        "write, to let it write them; that list replaces every default"
    )


def _change_all(check_ids: str) -> str:
    return (
        f"give checks {check_ids} protected_paths in the spec, without the paths the task must "
        "write, to let it write them; that list replaces every default"
    )


def _blocked(
    spec: HandoffSpec, check_id: str, protected: tuple[str, ...], refusing: tuple[str, ...]
) -> list[str]:
    """A warning for each writable path of a task that a default protected path covers, unless
    `_unwritable` refuses the task, which it does for the `refusing` paths only."""
    return [
        f"task {task.id} may write {pattern}, which the default protected path {pin} of check "
        f"{check_id} blocks; {_change(check_id)}"
        for task in spec.tasks
        if check_id in task.check_ids and not _every_path_covered(task.writable, refusing)
        for pattern in task.writable
        for pin in protected
        if _covered(pin, pattern)
    ]


def _could_add(spec: HandoffSpec, defaults: dict[str, tuple[str, ...]]) -> list[str]:
    """A warning for each task whose writable paths could create a path that a default protected
    path of a check some task runs covers, and that no default covers whole: the scope check
    refuses such an attempt after it was paid for. `defaults` maps a check to its Python default
    paths."""
    used = {check_id for task in spec.tasks for check_id in task.check_ids}
    found: list[str] = []
    for task in spec.tasks:
        reaching: dict[str, list[str]] = {}
        pins: list[str] = []
        owners: list[str] = []
        for check_id, protected in defaults.items():
            if check_id not in used:
                continue
            for pattern in task.writable:
                if any(_covered(pin, pattern) for pin in protected):
                    continue
                hit = [pin for pin in protected if globs_overlap(pin, pattern)]
                if hit:
                    reaching.setdefault(pattern, [])
                    pins += [pin for pin in hit if pin not in pins]
                    if check_id not in owners:
                        owners.append(check_id)
        if reaching:
            names = ", ".join(owners)
            found.append(
                f"task {task.id} may write {', '.join(reaching)}, which can create a path the "
                f"default protected paths {', '.join(pins)} of {'check' if len(owners) == 1 else 'checks'} "
                f"{names} cover, and an attempt that does is refused; "
                f"{_change(owners[0]) if len(owners) == 1 else _change_all(names)}"
            )
    return found


def _every_path_covered(writable: tuple[str, ...], protected: tuple[str, ...]) -> bool:
    return all(any(_covered(pin, pattern) for pin in protected) for pattern in writable)


def _left_unprotected(
    spec: HandoffSpec, check_id: str, found: dict[str, tuple[str, ...]], derived: tuple[str, ...]
) -> list[str]:
    """Drop from the check's defaults the paths init read from a manifest or cargo config that
    cover every writable path of a task, since that task could write nothing, and say so. The task
    may be changing that code on purpose; a protected_paths list in the spec replaces all the
    defaults, the manifest ones included."""
    if not derived:
        return []
    said: list[str] = []
    for task in spec.tasks:
        pinned = found[check_id]
        if check_id not in task.check_ids or not task.writable:
            continue
        if not _every_path_covered(task.writable, pinned) or _every_path_covered(
            task.writable, tuple(p for p in pinned if p not in derived)
        ):
            continue
        dropped = [p for p in derived if any(_covered(p, path) for path in task.writable)]
        found[check_id] = tuple(p for p in pinned if p not in dropped)
        shared = [t.id for t in spec.tasks if check_id in t.check_ids and t.id != task.id]
        also = f", and so for the tasks that share it ({', '.join(shared)})" if shared else ""
        said.append(
            f"task {task.id} may write only {', '.join(task.writable)}, inside "
            f"{', '.join(dropped)} of check {check_id}, which init read from a manifest or a "
            f"cargo config, so init left it unprotected for this check{also}; setting "
            "protected_paths on the check replaces all the defaults, the manifest ones included"
        )
    return said


def _doctest_imports(spec: HandoffSpec, check_id: str, reach: PytestReach) -> list[str]:
    """A warning for each task that may write a module a doctest run of the check imports at
    collection, which no protected path can stop without refusing every honest task."""
    if not (reach.real and reach.doctest):
        return []
    modules = [f"{d}/**/*.py" if d else "**/*.py" for d in reach.collected]
    modules += [f for f in reach.files if f.endswith(".py")]
    return [
        f"task {task.id} may write {pattern}, and check {check_id} runs pytest with doctests, "
        "which imports every module under the directories it collects; the task's code runs in "
        "that process"
        for task in spec.tasks
        if check_id in task.check_ids
        for pattern in task.writable
        if any(globs_overlap(module, pattern) for module in modules)
    ]


def _unwritable(spec: HandoffSpec, check_id: str, protected: tuple[str, ...]) -> list[str]:
    """A problem for each task whose every writable path a default protected path covers: every
    attempt would be refused after it was paid for."""
    return [
        f"task {task.id} may write only {', '.join(task.writable)}, which the default protected "
        f"paths of check {check_id} cover, so every attempt would be refused; {_change(check_id)}"
        for task in spec.tasks
        if check_id in task.check_ids
        and task.writable
        and _every_path_covered(task.writable, protected)
    ]


def _acceptance(
    spec: HandoffSpec,
    protection: dict[str, tuple[str, ...]],
    statements: dict[str, bytes],
    documents: dict[str, Plan],
    upstream: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    checks = []
    for check in spec.checks:
        item: dict[str, Any] = {
            "id": check.id,
            "adapter": CheckAdapter(check.kind).value,
            "version": 1,
            "environment": check_environment(spec, check.id),
            "argv": list(check.argv),
            "timeout_seconds": check.timeout_seconds,
        }
        if protection.get(check.id):
            item["protected_paths"] = list(protection[check.id])
        if check.held_out is not None:
            item["held_out"] = f"heldout/{check.id}"
        if check.feedback_pattern is not None:
            item["feedback_pattern"] = check.feedback_pattern
        if check.feedback_shows_output:
            item["feedback_shows_output"] = True
        if check.regression_guard:
            item["regression_guard"] = True
        if check.expected_failure is not None:
            item["expected_failure"] = check.expected_failure
        if check.normalize:
            item["normalize"] = list(check.normalize)
        if check.known_diffs:
            item["known_diffs"] = list(check.known_diffs)
        if check.covers:
            item["covers"] = list(check.covers)
        if check.expected_diff is not None:
            item["expected_diff"] = check.expected_diff
        if check.snapshot_files:
            item["snapshot_files"] = list(check.snapshot_files)
        checks.append(item)
    for task in spec.tasks:
        derived: list[dict[str, Any]] = []
        if task.id in statements:
            derived += proof_checks(task, statements[task.id], upstream.get(task.id))
        if task.id in documents:
            derived += document_checks(task, documents[task.id])
        if task.covers:
            for item in derived:
                item["covers"] = list(task.covers)
        checks += derived
    newer = any("normalize" in item or "known_diffs" in item for item in checks)
    snapshots = any(item["adapter"] == CheckAdapter.SNAPSHOT.value for item in checks)
    version = "1.2" if snapshots else "1.1" if newer else "1.0"
    found: dict[str, Any] = {"schema_version": version, "checks": checks}
    if spec.requirements:
        found["requirements"] = [item.model_dump() for item in spec.requirements]
    return found


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def _yaml(data: dict[str, Any]) -> str:
    return yaml.dump(
        data,
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        width=100,
        allow_unicode=True,
    )


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"


def held_dirs(spec: HandoffSpec) -> list[str]:
    """The directories of the bundle that hold held-out files: one per held-out check and proof task."""
    names = [f"heldout/{check.id}" for check in spec.checks if check.held_out is not None]
    return names + [held_dir(task) for task in spec.tasks if task.kind is TaskKind.LEAN_PROOF]


def _refusal(out: Path, force: bool, held: list[str]) -> str | None:
    if out.is_symlink():
        return f"{out} is a symlink"
    if out.exists() and not out.is_dir():
        return f"{out} exists and is not a directory"
    if out.is_dir():
        for name in (*WRITTEN, *(("heldout", *held) if held else ())):
            target = out / name
            plain = target.is_file() if name in WRITTEN else target.is_dir()
            if target.is_symlink() or (target.exists() and not plain):
                return f"{target} is a symlink or not a {'regular file' if name in WRITTEN else 'directory'}"
        if any(out.iterdir()) and not force:
            return f"{out} is not empty; pass --force to replace the files init writes"
    return None


def _brief(spec_path: Path, name: str) -> tuple[Path | None, str | None]:
    """The brief file inside the spec's directory, reached without a symlink."""
    resolved, why = inside(spec_path, name, "the brief", "file")
    if resolved is None:
        return None, why
    if not resolved.is_file() or looks_secret(resolved.name):
        return None, f"the brief {name} is not a plain document inside the spec's directory"
    return resolved, None


def _ignored_output_flag(spec: HandoffSpec) -> list[str]:
    """A warning for each check that sets feedback_shows_output, which changes nothing."""
    return [
        f"check {check.id} sets feedback_shows_output, which changes nothing: the worker is "
        "shown the declared test names its feedback pattern matches, never what the check printed"
        for check in spec.checks
        if check.feedback_shows_output
    ]


def _held_out(
    spec_path: Path, spec: HandoffSpec, repo: Path, warnings: list[str]
) -> tuple[dict[str, bytes], dict[str, bytes], list[str]]:
    """The held-out files by bundle path, the trusted statement of each proof task, and faults."""
    files: dict[str, bytes] = {}
    statements: dict[str, bytes] = {}
    problems: list[str] = []
    names = held_dirs(spec)
    problems += [
        f"{name} would hold two sets of files"
        for name in sorted(set(names))
        if names.count(name) > 1
    ]
    for check in spec.checks:
        if check.held_out is None:
            continue
        found, faults, notes = held_out_files(spec_path, check.held_out)
        problems += [f"check {check.id}: {fault}" for fault in faults]
        warnings += [f"check {check.id}: {note}" for note in notes]
        files |= {f"heldout/{check.id}/{path}": data for path, data in found.items()}
    for task in spec.tasks:
        if task.kind is not TaskKind.LEAN_PROOF:
            continue
        statement, why = proof_statement(repo, task)
        if statement is None:
            problems.append(why or f"task {task.id}: no proof statement")
            continue
        statements[task.id] = statement
        files[trusted_file(task)] = statement
    return files, statements, problems


def initialize(spec_path: Path, out: Path, repo: Path, force: bool = False) -> Initialized:
    """Write the handoff for a spec into `out`, but only once it passes prepare's checks.

    The held-out rule that a file would be captured into the source bundle runs in prepare.
    """
    result = Initialized(directory=out)
    spec, result.problems = read_spec(spec_path)
    if spec is None:
        return result
    refused = _refusal(out, force, held_dirs(spec))
    if refused:
        result.problems.append(refused)
    brief, why = _brief(spec_path, spec.brief)
    if why:
        result.problems.append(why)
    result.problems += overlap_problems(spec.tasks)
    try:
        commit = text(repo, "rev-parse", "HEAD")
    except GitError as error:
        result.problems.append(str(error))
        return result
    remote = origin_url(repo)
    repository = repository_name(remote) if remote else None
    if remote is None:
        result.problems.append("the checkout has no origin remote to take the repository from")
    elif repository is None:
        result.problems.append("the origin remote is not an owner/name remote")
    branch = spec.target_branch or _branch(repo)
    if branch is None:
        result.problems.append("HEAD is detached; give target_branch in the spec")
    context, problems = _context(repo, spec)
    result.problems += problems
    problems, notes = pin_findings(repo, spec)
    result.problems += problems
    result.warnings += notes
    result.problems += browser_problems(repo, spec)
    result.warnings += _ignored_output_flag(spec)
    held, statements, problems = _held_out(spec_path, spec, repo, result.warnings)
    authored_held = dict(held)
    result.problems += problems
    result.problems += snapshot_problems(spec, repo, held)
    upstream, copies, problems = upstream_files(repo, spec, statements)
    held |= copies
    result.problems += problems
    result.problems += _strays(out, held_dirs(spec), held)
    documents, problems, notes = document_plans(repo, spec)
    result.problems += problems
    result.warnings += notes
    paper = paper_file(spec.source) if spec.source else None
    if paper is not None and tracked_file(repo, paper) is None:
        result.problems.append(f"source names {paper}, which does not exist at HEAD")
    if repository is None:
        closed: tuple[int, ...] = ()
    else:
        closed, problems = closing_issues(spec.closes, repository)
        result.problems += problems
    if result.problems or repository is None or branch is None or brief is None:
        return result

    project = spec.project_id or slug(repository.split("/")[1])
    protection = _protection(spec, repo, result.warnings, result.problems)
    if result.problems:
        return result
    result.warnings += (
        _vendoring(spec, repo)
        + _packages(spec, repo)
        + install_warnings(spec, repo)
        + _links(spec, repo, protection)
        + change_notes(spec)
        + shared_path_warnings(spec.tasks)
    )
    files = {
        RUN_FILE: _yaml(_manifest(spec, repository, commit, branch, project, closed)).encode(),
        ACCEPTANCE_FILE: _json(
            _acceptance(spec, protection, statements, documents, upstream)
        ).encode(),
        CONTEXT_FILE: _json({"schema_version": "1.0", "tasks": context}).encode(),
        BRIEF_FILE: brief.read_bytes(),
        DECISIONS_FILE: b"",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".init-", dir=out.parent))
    try:
        for name, data in (files | held).items():
            (staging / name).parent.mkdir(parents=True, exist_ok=True)
            (staging / name).write_bytes(data)
        result.problems, warnings = _check(staging, out, repo, commit)
        result.warnings += warnings
        if result.problems:
            return result
        _install(staging, out, [*held_dirs(spec), *INSTALL_ORDER])
        result.written = True
        try:
            record_init(out, spec, authored_held, repo, commit)
        except (OSError, ValueError, GitError) as error:
            result.warnings.append(f"the authoring record was not written: {error}")
        result.ceiling = _ceiling_line(files[RUN_FILE])
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return result


def _ceiling_line(run: bytes) -> str | None:
    budget = Budget.model_validate(load_yaml(run.decode())["budget"])
    parts = [
        (budget.escalation_model_usd, "escalation pool"),
        (budget.breaker_model_usd, "breaker"),
    ]
    extra = [f"plus ${format_usd(amount)} {name}" for amount, name in parts if amount is not None]
    if not extra:
        return None
    return (
        f"ceiling ${format_usd(budget.gross_ceiling_usd)}: ${format_usd(budget.total_usd)} total "
        + " ".join(extra)
    )


def _install(staging: Path, out: Path, names: list[str]) -> None:
    """Swap staged files and directories into `out`; a failure puts back everything it moved."""
    made = not out.exists()
    out.mkdir(exist_ok=True)
    spare = staging / ".spare"
    spare.mkdir()
    steps: list[list[Any]] = []
    try:
        for index, name in enumerate(names):
            target = out / name
            target.parent.mkdir(exist_ok=True)
            old = spare / f"old-{index}"
            kept = target.exists()
            if kept:
                os.rename(target, old)
            steps.append([target, old if kept else None, spare / f"new-{index}", False])
            os.replace(staging / name, target)
            steps[-1][3] = True
    except BaseException:
        for target, old, trash, installed in reversed(steps):
            if installed:
                os.rename(target, trash)
            if old is not None:
                os.rename(old, target)
        with contextlib.suppress(OSError):
            (out / "heldout").rmdir()
            if made:
                out.rmdir()
        raise


def _strays(out: Path, names: list[str], held: dict[str, bytes]) -> list[str]:
    """What an earlier run left that this spec does not write: --force replaces only init's own files."""
    root = out / "heldout"
    if not root.is_dir() or root.is_symlink():
        return []
    problems: list[str] = []
    wanted = {name.split("/", 1)[1] for name in names}
    for child in sorted(root.iterdir()):
        if child.name not in wanted:
            problems.append(f"{child} is not written by this spec; delete it and run init again")
            continue
        planned = {name for name in held if name.startswith(f"heldout/{child.name}/")}
        for path in sorted(child.rglob("*")):
            if path.is_dir() and not path.is_symlink():
                continue
            if f"heldout/{child.name}/{path.relative_to(child).as_posix()}" not in planned:
                problems.append(f"{path} is not written by this spec; delete it and run init again")
    return problems


def _check(directory: Path, out: Path, repo: Path, commit: str) -> tuple[list[str], list[str]]:
    found = Prepared(directory=directory)
    manifest = load_manifest(directory / RUN_FILE, found)
    if manifest is None:
        return found.problems, found.warnings
    found.manifest = manifest
    acceptance = check_bundle(found, directory, manifest, repo, commit)
    held = held_out_prefixes(acceptance) if acceptance is not None else ()
    if acceptance is not None and held:
        files = list_files(directory, found, held)
        captured = Capture(base_commit=commit, commit=commit)
        found.problems += held_out_problems(
            directory, repo, captured, manifest, acceptance, files, location=out
        )
    return found.problems, found.warnings

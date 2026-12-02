"""Write a handoff directory from a spec. Derives what it can, validates with prepare's checks."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import yaml

from relay_cli.init_spec import HandoffSpec, TaskSpec, environment, read_spec, route_policy
from relay_cli.prepare import Prepared, check_bundle, load_manifest
from relay_cli.source import looks_secret
from relay_domain.acceptance import CheckAdapter
from relay_domain.bundle import BRIEF_FILE, DECISIONS_FILE, RUN_FILE
from relay_domain.environments import SHELL
from relay_domain.identifiers import fold
from relay_domain.manifest import PLATFORM_WORKER_CEILING, Execution
from relay_domain.money import format_usd
from relay_store.gitio import GitError, git, text

ACCEPTANCE_FILE = "acceptance.json"
CONTEXT_FILE = "context.json"
WRITTEN = (RUN_FILE, ACCEPTANCE_FILE, CONTEXT_FILE, BRIEF_FILE, DECISIONS_FILE)
PROFILE = "personal-standard@1"
RESERVE_SHARE = Decimal("0.20")
COMPUTE_USD = Decimal("0.50")
OTHER_USD = Decimal("0.50")
RUN_MARGIN_USD = Decimal("1.00")
CENT = Decimal("0.01")
_REMOTE = re.compile(r"[:/]([^/:]+)/([^/:]+?)(?:\.git)?/?$")


@dataclass
class Initialized:
    directory: Path
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    written: bool = False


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


def repository_name(remote: str) -> str | None:
    found = _REMOTE.search(remote.strip())
    return f"{found.group(1)}/{found.group(2)}" if found else None


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:63].strip("-")


def parallel_width(tasks: tuple[TaskSpec, ...]) -> int:
    """The most tasks that can run at once: the widest layer of the dependency graph."""
    known = {task.id for task in tasks}
    depth: dict[str, int] = {}

    def layer(task: TaskSpec, seen: frozenset[str]) -> int:
        if task.id not in depth:
            parents = [
                layer(other, seen | {task.id})
                for other in tasks
                if other.id in task.depends_on and other.id in known and other.id not in seen
            ]
            depth[task.id] = 1 + max(parents, default=0)
        return depth[task.id]

    layers = [layer(task, frozenset()) for task in tasks]
    return max(1, min(PLATFORM_WORKER_CEILING, max(layers.count(n) for n in set(layers))))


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
    pattern = wild[0].replace(".", r"\.").replace("*", "[^/]*").replace("?", "[^/]")
    return re.fullmatch(pattern, second if wild[0] == first else first) is not None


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
            for left in first.writable_paths:
                for right in second.writable_paths:
                    if paths_overlap(left, right):
                        problems.append(
                            f"tasks {first.id} and {second.id} do not depend on each other "
                            f"but may both write {left} and {right}"
                        )
    return problems


def _origin(repo: Path) -> str | None:
    found = git(repo, "config", "--get", "remote.origin.url", check=False)
    remote = found.stdout.decode(errors="replace").strip()
    return repository_name(remote) if remote else None


def _branch(repo: Path) -> str | None:
    found = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    return found.stdout.decode(errors="replace").strip() or None


def _context(repo: Path, spec: HandoffSpec) -> tuple[dict[str, list[dict[str, str]]], list[str]]:
    entries: dict[str, list[dict[str, str]]] = {}
    problems: list[str] = []
    for task in spec.tasks:
        entries[task.id] = []
        for path in task.context:
            if looks_secret(path):
                problems.append(f"task {task.id}: {path} looks like a secret, not context")
                continue
            blob = git(repo, "cat-file", "blob", f"HEAD:{path}", check=False)
            if blob.returncode != 0:
                problems.append(f"task {task.id}: context path {path} does not exist at HEAD")
                continue
            entries[task.id].append(
                {"path": path, "sha256": hashlib.sha256(blob.stdout).hexdigest()}
            )
    return entries, problems


def _manifest(
    spec: HandoffSpec, repository: str, commit: str, branch: str, project: str
) -> dict[str, Any]:
    tasks = []
    for task in spec.tasks:
        item: dict[str, Any] = {"id": task.id, "kind": task.kind.value}
        if task.depends_on:
            item["depends_on"] = list(task.depends_on)
        item |= {
            "environment": environment(task.kind),
            "goal": task.goal,
            "writable_paths": list(task.writable_paths),
            "model_budget_usd": format_usd(task.budget),
            "route_policy": route_policy(task.kind, task.tier),
            "acceptance_checks": list(task.checks),
        }
        tasks.append(item)
    execution: dict[str, Any] = {"max_parallel_tasks": parallel_width(spec.tasks)}
    if spec.deadline_hours is not None:
        execution["deadline_hours"] = spec.deadline_hours
    else:
        execution["deadline_hours"] = Execution.model_fields["deadline_hours"].default
    return {
        "schema_version": "1.0",
        "project_id": project,
        "source": {"repository": repository, "commit": commit, "target_branch": branch},
        "brief": BRIEF_FILE,
        "context": CONTEXT_FILE,
        "policy": {
            "project_profile": PROFILE,
            "autonomy": "routine_choices",
            "publication": spec.publication.value,
            "scope_changes": "ask_owner",
            "theorem_meaning_changes": "ask_owner",
        },
        "budget": budget_block([task.budget for task in spec.tasks]),
        "execution": execution,
        "tasks": tasks,
        "acceptance": {
            "checks_manifest": ACCEPTANCE_FILE,
            "require_all_tasks": True,
            "require_integrated_candidate_checks": True,
            "require_complete_audit": True,
        },
    }


def _acceptance(spec: HandoffSpec) -> dict[str, Any]:
    checks = []
    for check in spec.checks:
        item: dict[str, Any] = {
            "id": check.id,
            "adapter": CheckAdapter.COMMAND.value,
            "version": 1,
            "environment": SHELL,
            "argv": list(check.argv),
            "timeout_seconds": check.timeout_seconds,
        }
        if check.protected_paths:
            item["protected_paths"] = list(check.protected_paths)
        checks.append(item)
    return {"schema_version": "1.0", "checks": checks}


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


def _refusal(out: Path, force: bool) -> str | None:
    if out.exists() and not out.is_dir():
        return f"{out} exists and is not a directory"
    if out.is_dir() and any(out.iterdir()) and not force:
        return f"{out} is not empty; pass --force to replace the files init writes"
    return None


def initialize(spec_path: Path, out: Path, repo: Path, force: bool = False) -> Initialized:
    """Write the handoff for a spec into `out`, then check it the way prepare does."""
    result = Initialized(directory=out)
    spec, result.problems = read_spec(spec_path)
    if spec is None:
        return result
    refused = _refusal(out, force)
    brief = spec_path.parent / spec.brief
    if refused:
        result.problems.append(refused)
    if looks_secret(spec.brief) or not brief.is_file():
        result.problems.append(f"the brief {spec.brief} is not a readable file next to the spec")
    result.problems += overlap_problems(spec.tasks)
    try:
        commit = text(repo, "rev-parse", "HEAD")
    except GitError as error:
        result.problems.append(str(error))
        return result
    repository = _origin(repo)
    if repository is None:
        result.problems.append("the checkout has no origin remote to take the repository from")
    branch = spec.target_branch or _branch(repo)
    if branch is None:
        result.problems.append("HEAD is detached; give target_branch in the spec")
    context, problems = _context(repo, spec)
    result.problems += problems
    if result.problems or repository is None or branch is None:
        return result

    project = spec.project_id or slug(repository.split("/")[1])
    files = {
        RUN_FILE: _yaml(_manifest(spec, repository, commit, branch, project)).encode(),
        ACCEPTANCE_FILE: _json(_acceptance(spec)).encode(),
        CONTEXT_FILE: _json({"schema_version": "1.0", "tasks": context}).encode(),
        BRIEF_FILE: brief.read_bytes(),
        DECISIONS_FILE: b"",
    }
    out.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (out / name).write_bytes(data)
    result.written = True
    result.problems, result.warnings = _check(out, repo, commit)
    return result


def _check(out: Path, repo: Path, commit: str) -> tuple[list[str], list[str]]:
    found = Prepared(directory=out)
    manifest = load_manifest(out / RUN_FILE, found)
    if manifest is not None:
        check_bundle(found, out, manifest, repo, commit)
    return found.problems, found.warnings

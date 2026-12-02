"""Write a handoff directory from a spec. Derives what it can, validates with prepare's checks."""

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

from relay_cli.init_spec import HandoffSpec, TaskSpec, environment, read_spec, route_policy
from relay_cli.prepare import Prepared, check_bundle, load_manifest
from relay_cli.source import looks_secret
from relay_domain.acceptance import CheckAdapter
from relay_domain.bundle import BRIEF_FILE, DECISIONS_FILE, RUN_FILE
from relay_domain.environments import SHELL
from relay_domain.identifiers import fold, glob_matches
from relay_domain.manifest import Execution
from relay_domain.money import format_usd
from relay_store.gitio import GitError, git, text

ACCEPTANCE_FILE = "acceptance.json"
CONTEXT_FILE = "context.json"
WRITTEN = (RUN_FILE, ACCEPTANCE_FILE, CONTEXT_FILE, BRIEF_FILE, DECISIONS_FILE)
REGULAR_MODES = ("100644", "100755")
PROFILE = "personal-standard@1"
RESERVE_SHARE = Decimal("0.20")
COMPUTE_USD = Decimal("0.50")
OTHER_USD = Decimal("0.50")
RUN_MARGIN_USD = Decimal("1.00")
CENT = Decimal("0.01")
_URL_REMOTE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?:[^/@\s]+@)?[^/@:\s]+(?::\d+)?"
    r"/(?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?/?"
)
_SCP_REMOTE = re.compile(
    r"(?:[^/@:\s]+@)?[^/@:\s]{2,}:(?P<owner>[^/:\s]+)/(?P<name>[^/:\s]+?)(?:\.git)?/?"
)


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
    """OWNER/NAME of a remote written as scheme://host/owner/name or host:owner/name, else None."""
    text_ = remote.strip()
    url = _URL_REMOTE.fullmatch(text_)
    if url is not None and url.group("scheme").lower() == "file":
        return None
    found = url or _SCP_REMOTE.fullmatch(text_)
    return f"{found.group('owner')}/{found.group('name')}" if found else None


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
            for left in first.writable_paths:
                for right in second.writable_paths:
                    if paths_overlap(left, right):
                        problems.append(
                            f"tasks {first.id} and {second.id} do not depend on each other "
                            f"but may both write {left} and {right}"
                        )
    return problems


def _origin(repo: Path) -> str | None:
    found = git(repo, "remote", "get-url", "origin", check=False)
    return found.stdout.decode(errors="replace").strip() if found.returncode == 0 else None


def _branch(repo: Path) -> str | None:
    found = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    return found.stdout.decode(errors="replace").strip() or None


def _tracked_file(repo: Path, path: str) -> bytes | None:
    """The bytes of a regular file the commit holds at exactly `path`, else None."""
    listed = git(repo, "ls-tree", "-z", "--full-tree", "HEAD", "--", path, check=False)
    entries = [entry for entry in listed.stdout.split(b"\0") if entry]
    if listed.returncode != 0 or len(entries) != 1:
        return None
    meta, _, name = entries[0].partition(b"\t")
    mode, kind, sha = meta.decode().split(" ")
    if name.decode(errors="replace") != path or kind != "blob" or mode not in REGULAR_MODES:
        return None
    return git(repo, "cat-file", "blob", sha, check=False).stdout


def _context(repo: Path, spec: HandoffSpec) -> tuple[dict[str, list[dict[str, str]]], list[str]]:
    entries: dict[str, list[dict[str, str]]] = {task.id: [] for task in spec.tasks}
    problems: list[str] = []
    for task in spec.tasks:
        for path in task.context:
            if looks_secret(path):
                problems.append(f"task {task.id}: {path} looks like a secret, not context")
                continue
            blob = _tracked_file(repo, path)
            if blob is None:
                problems.append(f"task {task.id}: context path {path} does not exist at HEAD")
                continue
            entries[task.id].append({"path": path, "sha256": hashlib.sha256(blob).hexdigest()})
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
    execution: dict[str, Any] = {"max_parallel_tasks": 1}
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
    if out.is_symlink():
        return f"{out} is a symlink"
    if out.exists() and not out.is_dir():
        return f"{out} exists and is not a directory"
    if out.is_dir():
        for name in WRITTEN:
            target = out / name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                return f"{target} is a symlink or not a regular file"
        if any(out.iterdir()) and not force:
            return f"{out} is not empty; pass --force to replace the files init writes"
    return None


def _brief(spec_path: Path, name: str) -> tuple[Path | None, str | None]:
    """The brief file inside the spec's directory, reached without a symlink."""
    base = spec_path.parent.resolve(strict=True)
    current = base
    for part in name.split("/"):
        current = current / part
        if current.is_symlink():
            return None, f"the brief {name} passes through the symlink {current.name}"
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None, f"the brief {name} is not a file inside the spec's directory"
    if not resolved.is_file() or looks_secret(resolved.name):
        return None, f"the brief {name} is not a plain document inside the spec's directory"
    return resolved, None


def initialize(spec_path: Path, out: Path, repo: Path, force: bool = False) -> Initialized:
    """Write the handoff for a spec into `out`, but only once it passes prepare's checks."""
    result = Initialized(directory=out)
    spec, result.problems = read_spec(spec_path)
    if spec is None:
        return result
    refused = _refusal(out, force)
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
    remote = _origin(repo)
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
    if result.problems or repository is None or branch is None or brief is None:
        return result

    project = spec.project_id or slug(repository.split("/")[1])
    files = {
        RUN_FILE: _yaml(_manifest(spec, repository, commit, branch, project)).encode(),
        ACCEPTANCE_FILE: _json(_acceptance(spec)).encode(),
        CONTEXT_FILE: _json({"schema_version": "1.0", "tasks": context}).encode(),
        BRIEF_FILE: brief.read_bytes(),
        DECISIONS_FILE: b"",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".init-", dir=out.parent))
    try:
        for name, data in files.items():
            (staging / name).write_bytes(data)
        result.problems, result.warnings = _check(staging, repo, commit)
        if result.problems:
            return result
        out.mkdir(exist_ok=True)
        for name in files:
            os.replace(staging / name, out / name)
        result.written = True
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return result


def _check(directory: Path, repo: Path, commit: str) -> tuple[list[str], list[str]]:
    found = Prepared(directory=directory)
    manifest = load_manifest(directory / RUN_FILE, found)
    if manifest is not None:
        check_bundle(found, directory, manifest, repo, commit)
    return found.problems, found.warnings

"""Hashes of what decides a check's verdict and what decides a task's.

A check fingerprint covers the fields in CHECK_FIELDS and the landing path and sha256 of each of
its held-out files. A task fingerprint covers the fields in TASK_FIELDS, the fingerprints of its
dependencies and of its checks.

Left out on purpose: the model budget and route policy (they change what a task costs, not what
it must deliver), the task id (identity is matched by the caller), the task environment (the worker
image does not decide acceptance), change_type (it names the commit, not the result), refactor (it
changes how prove grades the task, not what is accepted), and a check's feedback fields,
regression_guard, expected_failure, covers, source and instances (they shape what a worker is
told and how a check is scoped, not what it accepts).

A repository's notes are read in through relay_domain.handoff_notes.protect before anything is
hashed: a narrow note adds a protected path to every check, which decides acceptance, so it
changes the fingerprints. An inform note only shapes the brief and is never hashed.

Fields left at their default are not hashed, so adding a field with a default changes nothing.
FORMAT is the version of the encoding and of the field set; dropping a field or changing an
existing default bumps it, so a fingerprint of one format never equals one of another.
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition
from relay_domain.bundle import BundleFile
from relay_domain.held_out import landings
from relay_domain.manifest import RunManifest, Task

FORMAT = 1
DOMAIN = "relay.fingerprint"

CHECK_FIELDS = (
    "id",
    "adapter",
    "version",
    "environment",
    "argv",
    "timeout_seconds",
    "target",
    "target_sha256",
    "required_outputs",
    "allowed_axioms",
    "protected_paths",
    "held_out",
    "proof_file",
    "theorem",
    "upstream",
    "normalize",
    "known_diffs",
    "expected_diff",
    "snapshot_files",
)
NOT_DECIDING = (
    "feedback_pattern",
    "feedback_shows_output",
    "regression_guard",
    "expected_failure",
    "covers",
    "source",
    "instances",
)
UNORDERED_CHECK_FIELDS = ("allowed_axioms", "protected_paths", "required_outputs")
TASK_FIELDS = (
    "kind",
    "depends_on",
    "goal",
    "writable_paths",
    "trusted_target",
    "acceptance_checks",
    "change",
)
TASK_NOT_DECIDING = (
    "id",
    "change_type",
    "environment",
    "model_budget_usd",
    "route_policy",
    "refactor",
    "may_split",
)


def _digest(kind: str, content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{DOMAIN}\n{FORMAT}\n{kind}\n{text}".encode()).hexdigest()


def check_fingerprint(check: CheckDefinition, files: Sequence[BundleFile]) -> str:
    """The fingerprint of `check` over the bundle's file list. A Lean check's trusted statement
    is pinned by `target_sha256`, and its file is among the held-out files."""
    content = check.model_dump(mode="json", include=set(CHECK_FIELDS), exclude_defaults=True)
    for name in UNORDERED_CHECK_FIELDS:
        if name in content:
            content[name] = sorted(content[name])
    held = landings(check, files)
    if held:
        content["held_out_files"] = sorted([path, entry.sha256] for path, entry in held.items())
    return _digest("check", content)


def check_fingerprints(
    acceptance: AcceptanceManifest, files: Sequence[BundleFile]
) -> dict[str, str]:
    return {check.id: check_fingerprint(check, files) for check in acceptance.checks}


def task_fingerprints(
    manifest: RunManifest, acceptance: AcceptanceManifest, files: Sequence[BundleFile]
) -> dict[str, str]:
    """The fingerprint of each task, by id. A task's fingerprint holds those of its dependencies,
    so a change anywhere upstream changes every task downstream."""
    checks = check_fingerprints(acceptance, files)
    tasks = {task.id: task for task in manifest.tasks}
    found: dict[str, str] = {}

    def of(task: Task) -> str:
        if task.id not in found:
            found[task.id] = _digest(
                "task",
                {
                    "goal": task.goal,
                    "kind": task.kind.value,
                    "writable_paths": sorted(task.writable_paths),
                    "trusted_target": task.trusted_target,
                    "dependencies": {name: of(tasks[name]) for name in task.depends_on},
                    "checks": {name: checks[name] for name in task.acceptance_checks},
                    **({"change": True} if task.change else {}),
                },
            )
        return found[task.id]

    for task in manifest.tasks:
        of(task)
    return found

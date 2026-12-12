"""Hashes of what decides a check's verdict and what decides a task's.

A fingerprint covers every field that changes what a check accepts, and for a task the goal,
the paths it may write, its trusted target, the fingerprints of its dependencies and of its
checks. It leaves out the model budget and the route policy, which change what a task costs and
not what it must deliver.

FORMAT is the version of the encoding and of the field set; adding or dropping a field bumps it,
so a fingerprint of one format never equals one of another.
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition
from relay_domain.bundle import BundleFile
from relay_domain.manifest import RunManifest, Task
from relay_domain.proof import held_out_digests

FORMAT = 1
DOMAIN = "relay.fingerprint"

UNORDERED_CHECK_FIELDS = ("allowed_axioms", "protected_paths", "required_outputs")
NOT_DECIDING = ("feedback_pattern", "feedback_shows_output", "regression_guard")


def _digest(kind: str, content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{DOMAIN}\n{FORMAT}\n{kind}\n{text}".encode()).hexdigest()


def check_fingerprint(
    check: CheckDefinition, acceptance: AcceptanceManifest, files: Sequence[BundleFile]
) -> str:
    """The fingerprint of `check`, with the digest of its held-out files taken from the bundle's
    file list as the proof records it. A Lean check's trusted statement is pinned by `target_sha256`
    and its file, held out with the rest, is part of that digest."""
    content = check.model_dump(mode="json", exclude=set(NOT_DECIDING))
    for name in UNORDERED_CHECK_FIELDS:
        content[name] = sorted(content[name])
    content["held_out_sha256"] = held_out_digests(acceptance, files).get(check.id)
    return _digest("check", content)


def check_fingerprints(
    acceptance: AcceptanceManifest, files: Sequence[BundleFile]
) -> dict[str, str]:
    return {check.id: check_fingerprint(check, acceptance, files) for check in acceptance.checks}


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
                },
            )
        return found[task.id]

    for task in manifest.tasks:
        of(task)
    return found

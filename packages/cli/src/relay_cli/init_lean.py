"""The trusted statement and the four Lean checks a proof task needs, derived from its proof file."""

import hashlib
from pathlib import Path, PurePosixPath
from typing import Any

from relay_cli.init_files import tracked_file
from relay_cli.init_spec import PROOF_SUFFIXES, TaskSpec
from relay_cli.lean_source import sorry_theorems
from relay_domain.acceptance import CheckAdapter
from relay_domain.environments import LEAN
from relay_store.gitio import git

ALLOWED_AXIOMS = ("propext", "Classical.choice", "Quot.sound")


def held_dir(task: TaskSpec) -> str:
    return f"heldout/{task.id}"


def trusted_target(task: TaskSpec) -> str:
    return f"trusted/{PurePosixPath(task.proof_file or '').name}"


def trusted_file(task: TaskSpec) -> str:
    return f"{held_dir(task)}/{trusted_target(task)}"


def proof_statement(repo: Path, task: TaskSpec) -> tuple[bytes | None, str | None]:
    """The proof file at HEAD, or why it cannot be the statement of a proof task."""
    path = task.proof_file or ""
    changed = git(
        repo, "status", "--porcelain=v1", "-z", "--", f":(top,literal){path}", check=False
    )
    if changed.stdout.strip(b"\0"):
        return None, (
            f"task {task.id}: proof file {path} differs from HEAD or is untracked; "
            "commit it first, because the statement init trusts is the one at HEAD"
        )
    blob = tracked_file(repo, path)
    if blob is None:
        return None, f"task {task.id}: proof file {path} is not a regular file at HEAD"
    try:
        names = sorry_theorems(blob.decode("utf-8"))
    except UnicodeDecodeError:
        return None, f"task {task.id}: proof file {task.proof_file} is not UTF-8 text"
    if task.theorem not in names:
        held = ", ".join(names) if names else "none"
        return None, (
            f"task {task.id}: {task.proof_file} at HEAD has no theorem {task.theorem} left to "
            f"sorry; the public theorems it leaves to sorry are {held}"
        )
    return blob, None


def proof_checks(task: TaskSpec, statement: bytes) -> list[dict[str, Any]]:
    """The build, statement, axioms and kernel checks of a proof task, in the order tasks list them."""
    base = {"version": 1, "environment": LEAN}
    proof = {"proof_file": task.proof_file}
    ids = {name: f"{task.id}-{name}" for name in PROOF_SUFFIXES}
    return [
        {
            "id": ids["builds"],
            "adapter": CheckAdapter.LEAN_BUILD.value,
            **base,
            "timeout_seconds": task.build_timeout_seconds,
            **proof,
        },
        {
            "id": ids["statement"],
            "adapter": CheckAdapter.LEAN_CHALLENGE.value,
            **base,
            "timeout_seconds": task.check_timeout_seconds,
            **proof,
            "target": trusted_target(task),
            "target_sha256": hashlib.sha256(statement).hexdigest(),
            "held_out": held_dir(task),
        },
        {
            "id": ids["axioms"],
            "adapter": CheckAdapter.LEAN_AXIOMS.value,
            **base,
            "timeout_seconds": task.check_timeout_seconds,
            **proof,
            "allowed_axioms": list(ALLOWED_AXIOMS),
        },
        {
            "id": ids["kernel"],
            "adapter": CheckAdapter.LEAN_RECHECK.value,
            **base,
            "timeout_seconds": task.check_timeout_seconds,
            **proof,
        },
    ]

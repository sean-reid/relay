"""The four Lean checks that pin and judge one proof file against a trusted statement."""

import hashlib
from collections.abc import Sequence
from typing import Any

from relay_domain.acceptance import CheckAdapter
from relay_domain.environments import LEAN

PROOF_SUFFIXES = ("builds", "statement", "axioms", "kernel")
ALLOWED_AXIOMS = ("propext", "Classical.choice", "Quot.sound")


def proof_check_set(
    name: str,
    proof_file: str,
    statement: bytes,
    theorem: str,
    *,
    target: str,
    held_out: str,
    build_seconds: int,
    check_seconds: int,
    axioms: Sequence[str] = ALLOWED_AXIOMS,
    environment: str = LEAN,
    upstream: Sequence[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The build, statement, axioms and kernel checks of `proof_file`, each id `name-<suffix>`.

    `theorem` is the full name the statement check looks for in the trusted file `statement`,
    which the checks pin by hash and find under `held_out` at `target`. `extra` adds fields to
    the statement check."""
    base = {"version": 1, "environment": environment}
    proof = {"proof_file": proof_file}
    ids = {suffix: f"{name}-{suffix}" for suffix in PROOF_SUFFIXES}
    return [
        {
            "id": ids["builds"],
            "adapter": CheckAdapter.LEAN_BUILD.value,
            **base,
            "timeout_seconds": build_seconds,
            **proof,
        },
        {
            "id": ids["statement"],
            "adapter": CheckAdapter.LEAN_CHALLENGE.value,
            **base,
            "timeout_seconds": check_seconds,
            **proof,
            "target": target,
            "target_sha256": hashlib.sha256(statement).hexdigest(),
            "theorem": theorem,
            "held_out": held_out,
            **({"upstream": list(upstream)} if upstream else {}),
            **(extra or {}),
        },
        {
            "id": ids["axioms"],
            "adapter": CheckAdapter.LEAN_AXIOMS.value,
            **base,
            "timeout_seconds": check_seconds,
            **proof,
            "allowed_axioms": list(axioms),
        },
        {
            "id": ids["kernel"],
            "adapter": CheckAdapter.LEAN_RECHECK.value,
            **base,
            "timeout_seconds": check_seconds,
            **proof,
        },
    ]

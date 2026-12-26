"""What the real-image tests of a proof file with project imports share."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from lean_support import lean

from relay_controller.container import DockerSandbox
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, shared_steps
from relay_domain.acceptance import CheckDefinition, CheckOutcome

P, F, N = CheckOutcome.PASSED, CheckOutcome.FAILED, CheckOutcome.NOT_RUN
HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (F, "kernel: rejected")]
CHANGED = [
    (P, ""),
    (
        F,
        "declarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (P, ""),
    (P, ""),
]

DEFS = "def double (n : Nat) : Nat := n + n\n"
A_STATEMENT = (
    "import Lib.Defs\n\ndef triple (n : Nat) : Nat := n + n + n\n\n"
    "theorem double_two : double 2 = 4 := by\n  sorry\n"
)
A_PROOF = A_STATEMENT.replace("sorry", "rfl")
B_STATEMENT = (
    "import Lib.Defs\nimport Lib.A\n\n"
    "theorem two_triples : triple 1 + double 4 = 11 := by\n  sorry\n"
)
B_PROOF = B_STATEMENT.replace("sorry", "have _ := double_two\n  rfl")
ENTRIES = [
    {
        "module": "Lib.Defs",
        "path": "Lib/Defs.lean",
        "sha256": hashlib.sha256(DEFS.encode()).hexdigest(),
    },
    {
        "module": "Lib.A",
        "path": "Lib/A.lean",
        "sha256": hashlib.sha256(A_STATEMENT.encode()).hexdigest(),
        "owner": "a",
    },
]


Upstream = list[tuple[str, str, str | None]]
CHAIN: Upstream = [("Lib.Defs", DEFS, None), ("Lib.A", A_STATEMENT, "a")]


def entries(upstream: Upstream) -> list[dict[str, str]]:
    return [
        {
            "module": module,
            "path": module.replace(".", "/") + ".lean",
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        | ({"owner": owner} if owner else {})
        for module, text, owner in upstream
    ]


def checks(statement: str, proof_file: str, upstream: Upstream) -> list[CheckDefinition]:
    base = {"proof_file": proof_file}
    digest = hashlib.sha256(statement.encode()).hexdigest()
    return [
        lean("lean_build", 600, **base),
        lean(
            "lean_challenge",
            600,
            target="trusted/B.lean",
            target_sha256=digest,
            upstream=entries(upstream),
            **base,
        ),
        lean(
            "lean_axioms", 600, allowed_axioms=["propext", "Classical.choice", "Quot.sound"], **base
        ),
        lean("lean_recheck", 600, **base),
    ]


def _setup(
    tmp_path: Path,
    files: dict[str, str],
    statement: str,
    proof_file: str,
    upstream: Upstream | None,
) -> tuple[Plan, list[CheckDefinition], Path, Path]:
    tree = tmp_path / "tree"
    for path, text in files.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text, encoding="utf-8")
    held = tmp_path / "held"
    held.mkdir()
    chosen = CHAIN if upstream is None else upstream
    copies = []
    for index, (_, text, _) in enumerate(chosen):
        (held / f"{index}.lean").write_text(text, encoding="utf-8")
        copies.append(held / f"{index}.lean")
    (held / "target.lean").write_text(statement, encoding="utf-8")
    definitions = checks(statement, proof_file, chosen)
    plan = shared_steps(definitions)
    assert plan is not None
    return replace(plan, trusted_upstream=tuple(copies)), definitions, tree, held / "target.lean"


def staged(
    tmp_path: Path,
    files: dict[str, str],
    statement: str = B_STATEMENT,
    proof_file: str = "Lib/B.lean",
    upstream: Upstream | None = None,
) -> tuple[Plan, list[CheckDefinition], Path, Path]:
    """The plan, checks, tree and trusted file of the task `judge` runs."""
    return _setup(tmp_path, files, statement, proof_file, upstream)


def judge(
    sandbox: DockerSandbox,
    tmp_path: Path,
    files: dict[str, str],
    statement: str = B_STATEMENT,
    proof_file: str = "Lib/B.lean",
    upstream: Upstream | None = None,
) -> list[tuple[CheckOutcome, str]]:
    """The four Lean checks of the proof task B, whose trusted file is `statement`, over a tree
    holding `files`."""
    plan, definitions, tree, target = _setup(tmp_path, files, statement, proof_file, upstream)
    logs = {item.id: tmp_path / f"{item.id}.log" for item in definitions}
    found = LeanContainers(sandbox).run(plan, definitions, tree, target, logs)
    return [(found[item.id].outcome, found[item.id].detail) for item in definitions]


def exported(
    sandbox: DockerSandbox,
    tmp_path: Path,
    files: dict[str, str],
    statement: str = B_STATEMENT,
    proof_file: str = "Lib/B.lean",
) -> list[dict[str, Any]]:
    """The records of the export the build container makes of the proof file."""
    plan, _, tree, target = _setup(tmp_path, files, statement, proof_file, None)
    root = tmp_path / "scratch"
    root.mkdir()
    made, step = LeanContainers(sandbox).build(plan, tree, target, root, root / "build.log")
    assert made is not None, step
    return [json.loads(line) for line in made.read_text().splitlines()]


def chain(**changes: str) -> dict[str, str]:
    return {
        "Lib/Defs.lean": DEFS,
        "Lib/A.lean": A_PROOF,
        "Lib/B.lean": B_PROOF,
    } | changes

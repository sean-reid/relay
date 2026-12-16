"""The Lean container runner and the four-check verdicts the Docker tests read."""

import hashlib
from pathlib import Path

import pytest
from lean_support import PROOF_FILE, TRUSTED, fixture_checks

from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_domain.acceptance import CheckOutcome

P, F, N = CheckOutcome.PASSED, CheckOutcome.FAILED, CheckOutcome.NOT_RUN
ORDER = ("proof-builds", "proof-statement", "proof-axioms", "proof-kernel")


@pytest.fixture(scope="module")
def runner(lean_sandboxes: Sandboxes) -> ContainerRunner:
    lean_sandboxes.ready(["lean@4.36.0"])
    return ContainerRunner(lean_sandboxes)


def verdicts(
    runner: ContainerRunner,
    tmp_path: Path,
    text: str,
    build_seconds: int | None = None,
    trusted: Path = TRUSTED,
    target: str = "trusted/EvenAdd.lean",
    theorem: str = "even_add_even",
) -> list[tuple[CheckOutcome, str]]:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(text, encoding="utf-8")
    checks = [
        item.model_copy(update={"target_sha256": hashlib.sha256(trusted.read_bytes()).hexdigest()})
        if item.target_sha256
        else item
        for item in fixture_checks(build_seconds, theorem=theorem)
    ]
    held = {"proof-statement": {target: trusted}}
    records = run_all_checks(checks, tree, "c" * 40, tmp_path / "run", "evidence", runner, held)
    assert [r.check_id for r in records] == list(ORDER)
    return [(r.outcome, r.detail) for r in records]


HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (F, "kernel: rejected")]
CHANGED = [(P, ""), (F, "statement: changed"), (P, ""), (P, "")]
NOT_THEOREM = [(P, ""), (F, "kind: not a theorem"), (P, ""), (P, "")]
ADDED_AXIOM = [
    (P, ""),
    (
        F,
        "declarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (F, "axioms: other"),
    (F, "kernel: rejected"),
]
ABSENT = [
    (P, ""),
    (
        F,
        "kind: not a theorem\ndeclarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (P, ""),
    (P, ""),
]

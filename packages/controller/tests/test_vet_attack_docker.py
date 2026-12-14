"""The attempts at a statement and its negation, checked by the real Lean checks in the real
Lean image. The model is a script that writes fixed files; everything after it is real."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from vet_attack_support import (
    NEGATED_OFF_BY_ONE,
    Scripted,
    Written,
    build,
)

from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.prove_handoff import load_handoff
from relay_controller.vet_attack import Attack
from relay_controller.vet_main import _evaluator
from relay_controller.workspace import Workspace
from relay_domain.vetting import StatementAttack
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

WRITTEN: Written = {
    ("off-by-one", "negation"): NEGATED_OFF_BY_ONE,
    ("vacuous", "proof"): "theorem never (n : Nat) (h : n < 0) : n = 5 := by\n  omega\n",
    ("unfinished", "proof"): "theorem unfinished (n : Nat) : n * n = n ^ 2 := by\n  sorry\n",
    ("unfinished", "negation"): (
        "theorem unfinished_negation : ¬ ∀ (n : Nat), n * n = n ^ 2 := by\n  sorry\n"
    ),
    ("native", "proof"): (
        "axiom cheat : 2 ^ 20 % 7 = 4\n\ntheorem power : 2 ^ 20 % 7 = 4 := cheat\n"
    ),
    ("original", "negation"): "theorem keep (n : Nat) : n + 0 = n := by\n  simp\n",
    ("renamed", "negation"): "theorem renamed_negation (n : Nat) : n + 0 = n := by\n  simp\n",
    ("different", "proof"): "theorem square (n : Nat) : n * n = n * n := rfl\n",
    ("different", "negation"): (
        "theorem square_negation : ¬ ∀ (n : Nat), n * n = n ^ 2 + 1 := by\n"
        "  intro h\n  have h0 := h 0\n  simp at h0\n"
    ),
}


def test_each_attempt_is_checked_as_a_worker_proof_is_and_read_as_a_statement_finding(
    repo: Repo, tmp_path: Path, lean_sandboxes: Sandboxes
) -> None:
    lean_sandboxes.ready(["lean@4.36.0"])
    out = build(repo, tmp_path)
    handoff = load_handoff(out)
    workspace = Workspace(tmp_path / "attack" / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    scripted = Scripted(workspace.commit_all, WRITTEN)
    attack = Attack(
        handoff,
        workspace,
        ContainerRunner(lean_sandboxes),
        scripted,
        _evaluator(lean_sandboxes),
        tmp_path / "attack",
        Decimal("0.10"),
    )
    found = {task.id: attack.statement(task.id) for task in handoff.manifest.tasks}

    def seen(name: str) -> StatementAttack:
        item = found[name]
        assert item is not None
        return item

    off, vacuous, unfinished = seen("off-by-one"), seen("vacuous"), seen("unfinished")
    native, different, unstated = seen("native"), seen("different"), seen("unstated")

    assert off.reading == "negation_proved"
    assert (off.negation.outcome, off.negation.turns, off.negation.proof_lines) == ("proved", 4, 3)
    assert off.proof.outcome == "not_proved"
    assert off.proof.detail == "the model found no proof"
    assert off.spent_usd == Decimal("0.03")
    assigned = next(a for a in scripted.assignments if a.task.id == "off-by-one-negation")
    assert assigned.route_policy == "small-code@1"
    assert assigned.task.model_budget_usd == Decimal("0.10")

    assert vacuous.reading == "proved"
    assert (vacuous.proof.turns, vacuous.proof.proof_lines) == (4, 1)
    assert vacuous.negation.outcome == "not_proved"

    assert unfinished.reading == "neither"
    assert "axioms: sorryAx" in unfinished.proof.detail
    assert "axioms: sorryAx" in unfinished.negation.detail

    assert native.reading == "neither"
    assert "declarations: changed" in native.proof.detail

    assert different.reading == "neither"
    assert "statement: changed" in different.proof.detail
    assert "statement: changed" in different.negation.detail

    for name in ("original", "renamed"):
        attack_of = seen(name)
        assert attack_of.negation.outcome == "not_proved"
        assert attack_of.reading == "neither"
    assert "statement: changed" in seen("renamed").negation.detail

    assert unstated.negation.outcome == "not_stated"
    assert "Lean does not accept it as the negation" in unstated.negation.detail
    assert unstated.reading == "neither"
    assert "unstated-negation" not in {a.task.id for a in scripted.assignments}

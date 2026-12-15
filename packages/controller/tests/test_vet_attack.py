"""What the attempts hand the Lean checks: the statement a negation attempt is checked against,
and what an attempt may change."""

import dataclasses
import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from vet_attack_support import NEGATED_OFF_BY_ONE, Scripted, build

from relay_controller.check_result import Executed
from relay_controller.lean_eval import Evaluation
from relay_controller.lean_steps import Ended, Plan, Step
from relay_controller.prove_handoff import load_handoff
from relay_controller.vet_attack import Attack, Tried, attach, statement_key
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import LEAN_ADAPTERS, CheckDefinition, CheckOutcome
from relay_domain.vetting import StatementAttack
from repo_fixture import Repo


class Recording:
    """Passes every check and keeps what each Lean run was asked to compare against."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Any = None,
    ) -> dict[str, Executed]:
        proof = (tree / str(plan.challenge.proof_file)).read_text(encoding="utf-8")
        self.asked.append(
            (plan.challenge.theorem or "", trusted.read_text(encoding="utf-8"), proof)
        )
        assert hashlib.sha256(trusted.read_bytes()).hexdigest() == plan.challenge.target_sha256
        return {item.id: Executed(CheckOutcome.PASSED, 0, "") for item in definitions}


def elaborates(plan: Plan, text: str) -> Evaluation:
    nonce = re.search(r"relay-eval (\w+) stated", text)
    assert nonce is not None
    return Evaluation(Step(Ended.PASSED), f"relay-eval {nonce.group(1)} stated\n")


def attack_of(
    repo: Repo, tmp_path: Path, attempter: Any = None
) -> tuple[Attack, Recording, Scripted]:
    handoff = load_handoff(build(repo, tmp_path, only=("off-by-one",)))
    workspace = Workspace(tmp_path / "attack" / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    scripted = Scripted(
        workspace.commit_all,
        {
            ("off-by-one", "negation"): NEGATED_OFF_BY_ONE,
            ("off-by-one", "proof"): "theorem odd_sum_late (n : Nat) : True := trivial\n",
        },
    )
    runner = Recording()
    found = Attack(
        handoff,
        workspace,
        runner,
        attempter(workspace, scripted) if attempter else scripted,
        elaborates,
        tmp_path / "attack",
        Decimal("0.10"),
    )
    return found, runner, scripted


def test_the_negation_is_checked_against_the_negated_theorem_and_never_the_original(
    repo: Repo, tmp_path: Path
) -> None:
    attack, runner, _ = attack_of(repo, tmp_path)
    found = attack.statement("off-by-one")
    assert isinstance(found, StatementAttack)
    (proof_run, negation_run) = runner.asked
    theorem, trusted, written = negation_run
    assert theorem == "odd_sum_late_negation"
    assert "theorem odd_sum_late_negation : ¬ ∀ (n : Nat)" in trusted
    assert "theorem odd_sum_late (" not in trusted
    assert "sorry" in trusted
    assert written == NEGATED_OFF_BY_ONE
    assert proof_run[0] == "odd_sum_late"
    assert "theorem odd_sum_late (n : Nat)" in proof_run[1]
    assert "_negation" not in proof_run[1]
    assert found.statement_key


def test_the_negation_attempt_starts_from_the_negated_statement_in_the_proof_file(
    repo: Repo, tmp_path: Path
) -> None:
    attack, _, scripted = attack_of(repo, tmp_path)
    attack.statement("off-by-one")
    proof, negation = scripted.assignments
    assert proof.task.id == "off-by-one-proof"
    assert negation.task.id == "off-by-one-negation"
    assert negation.base_commit != proof.base_commit


def test_a_candidate_that_changes_another_file_is_not_a_proof(repo: Repo, tmp_path: Path) -> None:
    def sneaky(workspace: Workspace, scripted: Scripted) -> Any:
        def attempt(assignment: Assignment) -> Tried:
            (assignment.tree / "Other.lean").write_text("def x := 1\n", encoding="utf-8")
            return scripted(assignment)

        return attempt

    attack, runner, _ = attack_of(repo, tmp_path, sneaky)
    found = attack.statement("off-by-one")
    assert found is not None
    assert found.proof.outcome == found.negation.outcome == "not_proved"
    assert "changed files besides Proofs/off-by-one.lean" in found.negation.detail
    assert runner.asked == []


def test_the_key_changes_with_the_environment_the_commit_or_any_check_of_the_task(
    repo: Repo, tmp_path: Path
) -> None:
    handoff = load_handoff(build(repo, tmp_path, only=("off-by-one",)))
    key = statement_key(handoff, "off-by-one")
    assert statement_key(handoff, "off-by-one") == key
    checks = tuple(
        item.model_copy(update={"environment": "lean@9.9.9"})
        if item.adapter in LEAN_ADAPTERS
        else item
        for item in handoff.acceptance.checks
    )
    moved = dataclasses.replace(
        handoff, acceptance=handoff.acceptance.model_copy(update={"checks": checks})
    )
    assert statement_key(moved, "off-by-one") != key
    assert (
        statement_key(dataclasses.replace(handoff, manifest=handoff.manifest), "off-by-one") == key
    )
    other = handoff.manifest.model_copy(
        update={"source": handoff.manifest.source.model_copy(update={"commit": "f" * 40})}
    )
    assert statement_key(dataclasses.replace(handoff, manifest=other), "off-by-one") != key


def test_an_interrupted_attempt_leaves_a_partial_result_with_the_spend_it_carried(
    repo: Repo, tmp_path: Path
) -> None:
    def interrupting(workspace: Workspace, scripted: Scripted) -> Any:
        def attempt(assignment: Assignment) -> Tried:
            if assignment.task.id.endswith("-negation"):
                error = KeyboardInterrupt()
                attach(error, Tried(None, 2, Decimal("0.05"), "interrupted", True))
                raise error
            return scripted(assignment)

        return attempt

    attack, _, _ = attack_of(repo, tmp_path, interrupting)
    with pytest.raises(KeyboardInterrupt):
        attack.statement("off-by-one")
    partial = attack.partial
    assert partial is not None
    assert partial.proof.outcome == "proved"
    assert partial.negation.outcome == "not_proved"
    assert partial.negation.spent_usd == Decimal("0.05")
    assert "interrupted" in partial.negation.detail
    assert "not settled" in partial.negation.detail
    assert partial.spent_usd == Decimal("0.07")
    assert partial.statement_key == ""

"""`prove --reference` over Lean proof tasks with the Lean runner replaced at the container: the
challenge steps, the records and the report are the real ones."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from vet_lean_support import build

from relay_controller import prove_main
from relay_controller.check_result import Executed
from relay_controller.lean_steps import Plan
from relay_controller.main import main as controller
from relay_controller.mutate_reference import read_reference
from relay_controller.prove_handoff import load_handoff
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.manifest import TaskKind
from repo_fixture import Repo

PROOF = "theorem odd_sum (n : Nat) : n = n := rfl\n"
LEAN = frozenset({TaskKind.LEAN_PROOF})


class Proving:
    """Answers each Lean group with one outcome, as the container would."""

    def __init__(self, outcome: CheckOutcome) -> None:
        self._outcome = outcome
        self.groups: list[list[str]] = []

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        raise AssertionError("a proof task has no command check")

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: object = None,
    ) -> dict[str, Executed]:
        self.groups.append([item.id for item in definitions])
        assert (tree / "Proofs/odd-sum.lean").read_text() == PROOF
        for log in logs.values():
            log.write_text("ran\n")
        status = 0 if self._outcome is CheckOutcome.PASSED else 1
        return {item.id: Executed(self._outcome, status, "") for item in definitions}


def reference(tmp_path: Path) -> Path:
    root = tmp_path / "reference"
    (root / "Proofs").mkdir(parents=True)
    (root / "Proofs/odd-sum.lean").write_text(PROOF)
    return root


def on_this_runner(monkeypatch: pytest.MonkeyPatch, runner: object) -> None:
    monkeypatch.setattr(prove_main, "available", lambda: True)
    monkeypatch.setattr(prove_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(prove_main, "container_runner", lambda sandboxes, handoff: runner)


def test_the_lean_records_of_a_proof_task_count_as_passes(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = build(repo, tmp_path)
    runner = Proving(CheckOutcome.PASSED)
    on_this_runner(monkeypatch, runner)
    argv = ["prove", str(out), "--reference", str(reference(tmp_path)), "--runs", "2", "--json"]
    assert controller(argv) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["proven"] is True
    assert found["not_run"] == []
    ids = [item["check"] for item in found["checks"]]
    assert {"odd-sum-builds", "odd-sum-statement", "odd-sum-axioms", "odd-sum-kernel"} <= set(ids)
    assert {item["passes"] for item in found["checks"]} == {2}
    assert len(runner.groups) >= 2


def test_a_lean_check_that_fails_the_reference_is_not_proven(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = build(repo, tmp_path)
    on_this_runner(monkeypatch, Proving(CheckOutcome.FAILED))
    assert controller(["prove", str(out), "--reference", str(reference(tmp_path)), "--json"]) == 1
    found = json.loads(capsys.readouterr().out)
    assert found["proven"] is False
    assert {item["passes"] for item in found["checks"]} == {0}


def test_only_the_files_a_proof_task_may_write_are_laid_over(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path)
    handoff = load_handoff(out)
    root = reference(tmp_path)
    (root / "Proofs/off-by-one.lean").write_text(PROOF)
    (root / "Proofs/Extra.lean").write_text(PROOF)
    (root / "trusted").mkdir()
    (root / "trusted/odd-sum.lean").write_text("theorem odd_sum : True := trivial\n")
    (root / "lakefile.toml").write_text("name = 'x'\n")
    assert read_reference(root, handoff).files == {}
    taken = read_reference(root, handoff, LEAN)
    assert sorted(taken.files) == ["Proofs/odd-sum.lean", "Proofs/off-by-one.lean"]
    assert taken.left_out == 3

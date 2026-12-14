"""What vet and review say about statements when no Lean container runs."""

import dataclasses
import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner
from vet_lean_support import build

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_controller import vet_main
from relay_controller.lean_eval import Evaluation
from relay_controller.lean_steps import Ended, Step
from relay_controller.main import main as controller
from relay_controller.prove_handoff import load_handoff
from relay_controller.vet_lean import statements
from relay_domain.vetting import (
    VETTING_FILE,
    ProofAttempt,
    StatementAttack,
    VettedStatement,
    VettingRecord,
)
from repo_fixture import Repo


def review(out: Path, repo: Repo, *flags: str) -> str:
    return CliRunner().invoke(app, ["review", str(out), "--repo", str(repo.root), *flags]).output


def vet_and_prepare(out: Path, repo: Repo) -> None:
    assert controller(["vet", str(out)]) == 0
    assert prepare(out, repo.root).ready


def test_without_docker_the_instances_are_recorded_as_not_evaluated(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: False)
    out = build(repo, tmp_path)
    vet_and_prepare(out, repo)
    screen = review(out, repo)
    assert "NOT EVALUATED: no Lean container was available" in screen
    found = json.loads(review(out, repo, "--json"))["vetting"]
    assert found["flags"][0] == (
        "task odd-sum: instances were not evaluated; no Lean container was available"
    )
    assert {r["result"] for s in found["statements"] for r in s["instances"]} == {"error"}


def test_a_statement_with_no_instances_shows_its_source_and_says_it_was_not_evaluated(
    repo: Repo, tmp_path: Path
) -> None:
    out = build(repo, tmp_path, listed=False)
    vet_and_prepare(out, repo)
    screen = review(out, repo)
    assert "source: The sum of the first n odd numbers is n squared." in screen
    assert "statement: theorem odd_sum (n : Nat)" in screen
    assert "no instances listed, so the statement was not evaluated" in screen
    assert json.loads(review(out, repo, "--json"))["vetting"]["flags"] == []


def test_changing_the_instances_after_vet_makes_the_result_stale(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: False)
    out = build(repo, tmp_path)
    vet_and_prepare(out, repo)
    path = out / "acceptance.json"
    found = json.loads(path.read_text())
    statement = next(c for c in found["checks"] if c["id"] == "odd-sum-statement")
    statement["instances"].append({"args": "7", "expect": True})
    path.write_text(json.dumps(found))
    assert prepare(out, repo.root).ready
    screen = review(out, repo)
    assert "Not vetted; run relay-controller vet again." in screen
    assert "STATEMENTS" not in screen
    assert (out / VETTING_FILE).is_file()


def test_a_killed_evaluation_records_every_instance_as_not_evaluated_with_the_reason(
    repo: Repo, tmp_path: Path
) -> None:
    out = build(repo, tmp_path)
    killed = Evaluation(Step(Ended.OUT_OF_MEMORY, 8, "killed by the memory limit"), "")
    found = {item.task: item for item in statements(load_handoff(out), lambda plan, text: killed)}
    item = found["odd-sum"]
    assert not item.evaluated
    assert item.note == "killed by the memory limit"
    assert {r.result for r in item.instances} == {"error"}


def test_a_timed_out_evaluation_keeps_the_results_it_printed(repo: Repo, tmp_path: Path) -> None:
    out = build(repo, tmp_path)

    def cut(plan: object, text: str) -> Evaluation:
        nonce = re.search(r"relay-eval (\w+) 0 ", text)
        assert nonce is not None
        step = Step(Ended.TIMED_OUT, None, "ran out of time")
        return Evaluation(step, f"relay-eval {nonce.group(1)} 0 true\n")

    item = {i.task: i for i in statements(load_handoff(out), cut)}["odd-sum"]
    assert item.evaluated
    assert [(r.result, r.detail) for r in item.instances] == [
        ("true", ""),
        ("error", "ran out of time"),
        ("error", "ran out of time"),
    ]


def test_a_task_whose_trusted_file_is_missing_is_not_evaluated_and_says_why(
    repo: Repo, tmp_path: Path
) -> None:
    out = build(repo, tmp_path)
    bare = dataclasses.replace(load_handoff(out), held_out={})

    def refuse(plan: object, text: str) -> Evaluation:
        raise AssertionError("nothing to evaluate")

    found = statements(bare, refuse)
    assert {item.task for item in found} == {"odd-sum", "off-by-one", "namespaced", "any-function"}
    for item in found:
        assert not item.evaluated
        assert "not in the handoff" in item.note


def _attempt(outcome: str, turns: int = 0, lines: int = 0, cost: str = "0") -> ProofAttempt:
    return ProofAttempt.model_validate(
        {"outcome": outcome, "turns": turns, "proof_lines": lines, "spent_usd": cost}
    )


def _tried_as(found: dict[str, StatementAttack]) -> Callable[..., tuple[VettedStatement, ...]]:
    def tried(
        handoff: object,
        sandboxes: object,
        run: object,
        scratch: object,
        kept: tuple[VettedStatement, ...],
        args: object,
    ) -> tuple[VettedStatement, ...]:
        return tuple(item.model_copy(update={"attack": found.get(item.task)}) for item in kept)

    return tried


ATTACKS = {
    "off-by-one": StatementAttack(
        proof=_attempt("not_proved", 6, 0, "0.04"), negation=_attempt("proved", 5, 3, "0.03")
    ),
    "odd-sum": StatementAttack(
        proof=_attempt("proved", 2, 4, "0.01"), negation=_attempt("not_proved", 6, 0, "0.02")
    ),
    "namespaced": StatementAttack(
        proof=_attempt("not_proved", 6, 0, "0.02"), negation=_attempt("not_stated")
    ),
}


def test_the_review_screen_shows_what_the_proof_attempts_found(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "_tried", _tried_as(ATTACKS))
    out = build(repo, tmp_path, listed=False)
    assert controller(["vet", str(out), "--try-proofs"]) == 0
    said = capsys.readouterr().out
    assert "task off-by-one: negation proved, the statement is false as written" in said
    assert "task odd-sum: proved in 2 turns, likely trivial or vacuous" in said
    assert "task namespaced: neither proved" in said
    assert "spent $0.12 on the proof attempts" in said
    assert prepare(out, repo.root).ready

    screen = review(out, repo)
    assert (
        "NEGATION PROVED in 5 turns, 3 lines: the statement is false as written (spent $0.07)"
        in screen
    )
    assert "proved in 2 turns, 4 lines: likely trivial or vacuous (spent $0.03)" in screen
    assert "neither proved (spent $0.02)" in screen
    assert "could not state the negation" in screen
    found = json.loads(review(out, repo, "--json"))["vetting"]
    by_task = {item["task"]: item for item in found["statements"]}
    assert by_task["off-by-one"]["attack"]["reading"] == "negation_proved"
    assert by_task["off-by-one"]["attack"]["negation"]["proof_lines"] == 3
    assert by_task["any-function"]["attack"] is None
    assert any("proved the negation in 5 turns" in line for line in found["flags"])


def test_the_attempts_are_not_vetted_once_the_acceptance_file_changes(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "_tried", _tried_as(ATTACKS))
    out = build(repo, tmp_path, listed=False)
    assert controller(["vet", str(out), "--try-proofs"]) == 0
    path = out / "acceptance.json"
    found = json.loads(path.read_text())
    next(c for c in found["checks"] if c["id"] == "odd-sum-statement")["timeout_seconds"] += 1
    path.write_text(json.dumps(found))
    assert prepare(out, repo.root).ready
    screen = review(out, repo)
    assert "Not vetted; run relay-controller vet again." in screen
    assert "NEGATION PROVED" not in screen


def test_without_the_flag_no_model_is_asked(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: False)

    def refuse(*args: object) -> None:
        raise AssertionError("a model was asked")

    monkeypatch.setattr(vet_main, "_tried", refuse)
    out = build(repo, tmp_path)
    assert controller(["vet", str(out)]) == 0
    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    assert all(item.attack is None for item in record.statements)


def test_trying_proofs_without_docker_is_refused(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: False)
    out = build(repo, tmp_path)
    assert controller(["vet", str(out), "--try-proofs"]) == 4
    assert "needs Docker" in capsys.readouterr().err
    assert not (out / VETTING_FILE).exists()


def test_trying_proofs_without_a_provider_key_is_refused_before_any_image_is_built(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY", raising=False)
    out = build(repo, tmp_path)
    assert controller(["vet", str(out), "--try-proofs"]) == 4
    assert "RELAY_PROVIDER_API_KEY is not set" in capsys.readouterr().err
    assert not (out / VETTING_FILE).exists()


@pytest.mark.parametrize("flag", [["--try-spend-usd", "0"], ["--try-turns", "0"]])
def test_a_spend_or_turn_limit_must_be_positive(
    repo: Repo, tmp_path: Path, flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path)
    with pytest.raises(SystemExit):
        controller(["vet", str(out), "--try-proofs", *flag])
    assert "positive" in capsys.readouterr().err

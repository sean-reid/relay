import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_support import PROOF_FILE, TRUSTED
from prove_support import prepared, replace

from relay_controller.main import main
from relay_controller.prove import _facts
from relay_controller.prove_classify import Kind
from relay_controller.prove_handoff import load_handoff
from relay_controller.prove_report import CheckLine
from relay_domain.bundle import INDEX_FILE
from repo_fixture import Repo

PROTECTED = ["tests/**"]


def edits(*changes: tuple[str, dict[str, Any]]) -> Callable[[dict[str, Any]], None]:
    def apply(checks: dict[str, Any]) -> None:
        for check_id, fields in changes:
            replace(checks, check_id, **fields)

    return apply


def prove(
    directory: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any], dict[str, dict[str, Any]]]:
    code = main(["prove", str(directory), "--json"])
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for task in document["tasks"] for c in task["checks"]}
    return code, document, found


def test_a_passing_guard_beside_a_failing_check_is_accepted(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-no-overlay", regression_guard=True),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert found["api-no-overlay"]["classification"] == "passes"
    assert found["api-no-overlay"]["strength"] == "guard"
    assert found["api-no-overlay"]["guard"] is True


def test_a_guard_that_fails_guards_nothing(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-no-overlay", argv=["false"], regression_guard=True),
    )
    code, document, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "fails"
    assert found["api-no-overlay"]["strength"] == "unproven"
    assert "regression_guard" in found["api-no-overlay"]["advice"]
    assert document["proven"] is False


def test_a_guard_that_cannot_run_is_a_problem(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(
            c, "api-no-overlay", argv=["relay-no-such-program"], regression_guard=True
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "wrong_reason"


def test_a_guard_beside_a_check_that_does_not_fail_properly_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=edits(
            ("api-no-overlay", {"regression_guard": True}),
            ("api-has-reach", {"argv": ["relay-no-such-program"]}),
            ("api-held-out", {"argv": ["true"], "feedback_pattern": None}),
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "passes"
    assert found["api-no-overlay"]["strength"] == "unproven"
    assert found["api-no-overlay"]["advice"] == "fix another check of the task so it fails now"


def test_a_plain_check_that_passes_says_how_to_proceed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["true"]))
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert "regression guard" in found["api-has-reach"]["advice"]
    assert main(["prove", str(directory)]) == 1
    assert "next: mark it a regression guard" in capsys.readouterr().out


def test_strength_follows_what_the_check_holds_out_and_protects(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=edits(
            ("api-held-out", {"protected_paths": PROTECTED}),
            ("api-has-reach", {"protected_paths": PROTECTED}),
            ("api-no-overlay", {"regression_guard": True}),
        ),
    )
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert {name: c["strength"] for name, c in found.items()} == {
        "api-has-reach": "adequate",
        "api-held-out": "strong",
        "api-no-overlay": "guard",
    }
    task = document["tasks"][0]
    assert task["strength"] == "adequate"
    assert task["strength_reason"].startswith("api-has-reach")


def test_a_task_of_unprotected_checks_is_weak_marked_and_still_proven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert {c["strength"] for c in found.values()} == {"weak"}
    assert {task["strength"] for task in document["tasks"]} == {"weak"}
    assert main(["prove", str(directory)]) == 0
    table = capsys.readouterr().out
    assert "! task api is weak" in table
    for word in ("strong:", "adequate:", "weak:", "guard:", "unproven:"):
        assert word in table


def test_an_unusual_exit_status_makes_a_protected_check_weak(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "guide-covers-both", protected_paths=PROTECTED),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert found["guide-covers-both"]["caution"] is not None
    assert found["guide-covers-both"]["strength"] == "weak"


def test_a_lean_check_is_unproven_with_its_structure(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, "lean-proof", files={PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    )
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert {c["strength"] for c in found.values()} == {"unproven"}
    assert {c["structure"] for c in found.values()} == {"ok"}
    assert document["tasks"][0]["strength"] == "unproven"


def test_the_document_names_the_handoff_it_describes(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    _, document, _ = prove(directory, capsys)
    index = json.loads((directory / INDEX_FILE).read_text())
    acceptance = hashlib.sha256((directory / "acceptance.json").read_bytes()).hexdigest()
    assert document["commit"] == repo.git("rev-parse", "HEAD")
    assert document["acceptance_sha256"] == acceptance
    assert document["manifest_sha256"] == index["manifest_sha256"]


def test_a_program_the_worker_may_write_exposes_the_check(repo: Repo) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(
            c, "api-has-reach", argv=["src/check.sh"], protected_paths=PROTECTED
        ),
    )
    handoff = load_handoff(directory)
    task = handoff.manifest.tasks[0]
    item = handoff.acceptance.check("api-has-reach")
    line = CheckLine(task.id, item.id, "command", Kind.FAILS, 1, "", 0.0)
    assert _facts(task, handoff, item, line).exposed is True
    line_two = CheckLine("cli", "cli-present", "command", Kind.FAILS, 1, "", 0.0)
    other = handoff.acceptance.check("cli-present")
    assert _facts(handoff.manifest.tasks[1], handoff, other, line_two).exposed is False

"""What prove says about listed tests, run through the real pytest on this machine."""

import json
import sys
import time
from dataclasses import replace as changed
from pathlib import Path
from typing import Any

import pytest
from prove_support import prepared, replace

from relay_controller.expected_tests import expected_tests
from relay_controller.main import main
from relay_controller.prove_classify import Kind
from relay_controller.prove_expected import Expectation
from relay_controller.prove_report import CheckLine, Report, TaskLine, as_json
from relay_controller.runners import Runner
from relay_domain.proof import ProofDocument, Strength
from repo_fixture import Repo

PYTEST = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-v"]
TESTS = "def test_a():\n    assert False\n\n\ndef test_b():\n    assert False\n"


def handoff(repo: Repo, source: str, *flags: str) -> Path:
    def edit(checks: dict[str, Any]) -> None:
        replace(
            checks,
            "api-has-reach",
            argv=[*PYTEST, *flags, "tests/test_reach.py"],
            protected_paths=["tests/**"],
        )

    return prepared(repo, acceptance=edit, files={"tests/test_reach.py": source})


def prove(directory: Path, *flags: str) -> int:
    return main(["prove", str(directory), "--runner", "local", *flags])


def test_the_table_says_how_many_tests_a_check_is_expected_to_run(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert prove(handoff(repo, TESTS)) == 0
    table = capsys.readouterr().out
    assert "expected: api-has-reach: pytest is expected to run 2 listed tests" in table
    assert "cli-present" not in table.split("expected:")[1:][0]
    assert table.count("expected:") == 1


def test_a_listed_name_with_no_result_beside_others_that_ran_is_a_caution(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert prove(handoff(repo, TESTS, "-x")) == 0
    table = capsys.readouterr().out
    assert "expected: api-has-reach: 1 of 2 listed tests show no result in the run" in table
    assert "test_b in tests/test_reach.py" in table


def test_the_caution_changes_neither_the_classification_nor_the_strength_nor_the_status(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def edit(checks: dict[str, Any]) -> None:
        for check_id, flags in (("api-has-reach", ["-x"]), ("cli-present", [])):
            replace(
                checks,
                check_id,
                argv=[*PYTEST, *flags, "tests/test_reach.py"],
                protected_paths=["tests/**"],
            )

    directory = prepared(repo, acceptance=edit, files={"tests/test_reach.py": TESTS})
    assert prove(directory, "--json") == 0
    captured = capsys.readouterr()
    assert "api-has-reach: 1 of 2 listed tests show no result" in captured.err
    assert "cli-present: 1 of 2" not in captured.err
    document = json.loads(captured.out)
    found = {c["id"]: c for task in document["tasks"] for c in task["checks"]}
    stopped, plain = found["api-has-reach"], found["cli-present"]
    for key in ("classification", "strength", "ok", "exit_status", "caution", "advice", "guard"):
        assert plain[key] == stopped[key], key


def test_the_json_document_has_no_new_field_and_the_notes_go_to_stderr(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert prove(handoff(repo, TESTS, "-x"), "--json") == 0
    out = capsys.readouterr()
    ProofDocument.model_validate_json(out.out)
    assert "listed" not in out.out
    assert "expected: api-has-reach: pytest is expected to run 2 listed tests" in out.err
    assert "1 of 2 listed tests show no result" in out.err


def test_a_run_that_never_got_as_far_as_a_test_says_nothing_of_a_missing_name(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = TESTS + "\nthis is not python (\n"
    assert prove(handoff(repo, broken)) in (0, 1)
    table = capsys.readouterr().out
    assert "show no result" not in table


def test_a_check_with_a_selection_the_lister_cannot_follow_says_so(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert prove(handoff(repo, TESTS, "-k", "test_a")) == 0
    table = capsys.readouterr().out
    assert (
        "api-has-reach: pytest selects tests the list does not follow, so none is listed" in table
    )
    assert "show no result" not in table


def test_a_check_with_an_unrecognised_runner_has_no_note(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert prove(prepared(repo)) == 0
    assert "expected:" not in capsys.readouterr().out


def test_the_protected_paths_decide_which_files_are_read(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def edit(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=[*PYTEST, "tests/test_reach.py"], protected_paths=[])

    directory = prepared(repo, acceptance=edit, files={"tests/test_reach.py": TESTS})
    assert prove(directory) == 0
    assert "pytest is expected to run 0 listed tests" in capsys.readouterr().out


def test_a_line_with_an_expectation_serialises_exactly_as_one_without() -> None:
    plain = CheckLine(
        "t", "c", "command", Kind.FAILS, 1, "r", 0.0, ok=True, strength=Strength.ADEQUATE
    )
    noted = changed(
        plain, expectation=Expectation(Runner.GO, 3, "1 of 3 listed tests show no result")
    )
    task = {"t": TaskLine(Strength.ADEQUATE, "why")}
    before = as_json(Report("a" * 40, "b" * 64, "c" * 64, {}, [plain], task))
    after = as_json(Report("a" * 40, "b" * 64, "c" * 64, {}, [noted], task))
    assert before == after
    ProofDocument.model_validate_json(after)


def test_the_seconds_of_a_check_do_not_include_the_time_spent_listing_its_tests(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = expected_tests

    def slow(*arguments: Any) -> Any:
        time.sleep(2)
        return real(*arguments)

    monkeypatch.setattr("relay_controller.prove_expected.expected_tests", slow)
    assert prove(handoff(repo, TESTS), "--json") == 0
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for task in document["tasks"] for c in task["checks"]}
    assert 0 < found["api-has-reach"]["seconds"] < 2

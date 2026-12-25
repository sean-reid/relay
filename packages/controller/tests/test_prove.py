import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, digest, prepared, reindex, replace

from relay_controller.main import main
from repo_fixture import Repo

PYTEST = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
SECRET = "the hidden answer"


def prove(
    directory: Path, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[int, dict[str, Any], str]:
    code = main(["prove", str(directory), "--runner", "local", "--json", *flags])
    out = capsys.readouterr()
    return code, json.loads(out.out) if out.out else {}, out.out + out.err


def checks(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for task in document["tasks"] for c in task["checks"]}


def test_every_check_failing_properly_proves_the_handoff(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    code, document, _ = prove(directory, capsys)
    found = checks(document)
    assert code == 0
    assert document["schema_version"] == "3.0"
    assert document["commit"] == repo.git("rev-parse", "HEAD")
    assert [task["id"] for task in document["tasks"]] == ["api", "cli", "guide"]
    assert {c["classification"] for c in found.values()} == {"fails"}
    assert {name: c["exit_status"] for name, c in found.items()} == {
        "api-has-reach": 1,
        "cli-present": 1,
        "guide-covers-both": 2,
    }
    assert {name for name, c in found.items() if c["caution"]} == {"guide-covers-both"}
    assert all(len(c["reason"]) <= 200 and c["seconds"] >= 0 for c in found.values())


def test_the_table_lists_each_check(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    directory = prepared(repo)
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    table = capsys.readouterr().out
    for name in ("api-has-reach", "cli-present", "guide-covers-both", "fails"):
        assert name in table


def test_a_check_that_passes_now_is_refused(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(
            c, "api-has-reach", argv=["grep", "-q", "nothing", "src/api.txt"]
        ),
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)
    assert code == 1
    assert found["api-has-reach"]["classification"] == "passes"
    assert found["cli-present"]["classification"] == "fails"


def test_a_failing_pytest_test_counts_as_failing(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "api-has-reach", argv=[*PYTEST, "tests/test_reach.py"]),
        files={"tests/test_reach.py": "def test_reach():\n    assert False\n"},
    )
    code, document, _ = prove(directory, capsys)
    assert code == 0
    assert checks(document)["api-has-reach"]["exit_status"] == 1
    assert checks(document)["api-has-reach"]["classification"] == "fails"


def test_a_pytest_test_that_imports_missing_code_in_its_body_counts_as_failing(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "def test_reach():\n    from reach import api\n    assert api() == 1\n"
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "api-has-reach", argv=[*PYTEST, "tests/test_reach.py"]),
        files={"tests/test_reach.py": body},
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-has-reach"]
    assert code == 0
    assert (found["classification"], found["exit_status"]) == ("fails", 1)


def test_a_pytest_file_that_imports_missing_code_at_the_top_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    top = "from reach import api\n\n\ndef test_reach():\n    assert api() == 1\n"
    directory = prepared(
        repo,
        acceptance=lambda c: replace(
            c, "api-has-reach", argv=[*PYTEST, "--continue-on-collection-errors", "tests"]
        ),
        files={"tests/test_reach.py": top, "tests/test_other.py": "def test_x():\n    assert 0\n"},
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-has-reach"]
    assert code == 1
    assert (found["classification"], found["exit_status"]) == ("wrong_reason", 1)
    assert found["reason"] == "pytest broke before or while collecting tests"


def test_a_pytest_collection_error_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "api-has-reach", argv=[*PYTEST, "tests/test_reach.py"]),
        files={"tests/test_reach.py": "def (:\n"},
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-has-reach"]
    assert code == 1
    assert (found["classification"], found["exit_status"]) == ("wrong_reason", 2)


def test_pytest_with_nothing_to_collect_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=[*PYTEST, "tests"])
    )
    code, document, _ = prove(directory, capsys)
    assert code == 1
    assert checks(document)["api-has-reach"]["classification"] == "wrong_reason"


def test_a_missing_program_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["relay-no-such-program"])
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-has-reach"]
    assert code == 1
    assert (found["classification"], found["exit_status"]) == ("wrong_reason", None)
    assert "relay-no-such-program" in found["reason"]


def test_a_check_that_runs_out_of_time_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "api-has-reach", argv=["sleep", "30"], timeout_seconds=1),
    )
    code, document, _ = prove(directory, capsys)
    assert code == 1
    assert checks(document)["api-has-reach"]["classification"] == "wrong_reason"


def test_held_out_checks_report_counts_and_never_content(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, "held-out")
    code, document, text = prove(directory, capsys)
    found = checks(document)
    assert code == 1
    assert found["api-held-out"]["classification"] == "fails"
    assert found["api-held-out"]["reason"] == "exit status 1, 3 distinct pattern matches"
    assert found["api-no-overlay"]["classification"] == "passes"
    table = main(["prove", str(directory), "--runner", "local"])
    text += capsys.readouterr().out
    assert table == 1
    for leaked in (SECRET, "case-1", "expected 1", "grep -q"):
        assert leaked not in text


def test_a_pattern_that_never_matches_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-held-out", feedback_pattern="never-[0-9]+"),
    )
    code, document, text = prove(directory, capsys)
    found = checks(document)["api-held-out"]
    assert code == 1
    assert found["classification"] == "wrong_reason"
    assert found["reason"] == "exit status 1, 0 distinct pattern matches"
    assert SECRET not in text


def test_a_proof_and_a_statement_with_sorry_are_in_order(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, "lean-proof", files={PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)
    assert code == 0
    assert {c["classification"] for c in found.values()} == {"not_executed"}
    assert {c["structure"] for c in found.values()} == {"ok"}
    assert "needs the container runner" in found["proof-builds"]["reason"]


def test_a_proof_without_sorry_is_not_in_order(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    done = TRUSTED.read_text(encoding="utf-8").replace("sorry", "exact ⟨by simpa, by omega⟩")
    directory = prepared(repo, "lean-proof", files={PROOF_FILE: done})
    code, document, _ = prove(directory, capsys)
    assert code == 1
    assert "has no sorry" in checks(document)["proof-builds"]["structure"]


def test_a_missing_proof_file_is_not_in_order(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, "lean-proof")
    code, document, _ = prove(directory, capsys)
    assert code == 1
    assert "not in the pinned commit" in checks(document)["proof-builds"]["structure"]


def test_a_directory_that_is_not_prepared_exits_two(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    for directory in (empty, tmp_path / "absent"):
        code, document, text = prove(directory, capsys)
        assert (code, document) == (2, {})
        assert "not a ready handoff" in text


def test_a_handoff_changed_after_prepare_exits_two(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    (directory / "brief.md").write_text("changed\n")
    code, _, text = prove(directory, capsys)
    assert code == 2
    assert "brief.md" in text


def test_the_handoff_and_the_project_are_left_alone(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    held = prepared(repo, "held-out")
    before = (digest(held), repo.snapshot(), repo.git("show-ref"))
    prove(held, capsys)
    assert (digest(held), repo.snapshot(), repo.git("show-ref")) == before


def test_temporary_trees_are_removed(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, "held-out")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    prove(directory, capsys)
    assert list(scratch.iterdir()) == []


def test_an_interrupt_removes_the_temporary_trees(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: c["checks"].append(
            command("interrupts", "sh", "-c", "kill -INT $PPID; sleep 30")
        ),
        touch=lambda d: _add_to_task(d, "interrupts"),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with pytest.raises(KeyboardInterrupt):
        main(["prove", str(directory), "--runner", "local"])
    assert list(scratch.iterdir()) == []


def _add_to_task(directory: Path, check_id: str) -> None:
    path = directory / "run.yaml"
    path.write_text(
        path.read_text().replace("acceptance_checks: [", f"acceptance_checks: [{check_id}, ")
    )


def test_a_relative_directory_works(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    monkeypatch.chdir(directory.parent)
    code, document, _ = prove(Path(directory.name), capsys)
    assert code == 0
    assert len(checks(document)) == 3


@pytest.mark.parametrize(("script", "status"), [("exit 126", 126), ("no-such-command-here", 127)])
def test_a_command_that_could_not_run_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str], script: str, status: int
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["sh", "-c", script])
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-has-reach"]
    assert code == 1
    assert (found["classification"], found["exit_status"]) == ("wrong_reason", status)


def test_a_held_out_check_that_passes_is_refused_with_its_status_only(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-held-out", argv=["true"], feedback_pattern=None),
    )
    code, document, _ = prove(directory, capsys)
    found = checks(document)["api-held-out"]
    assert code == 1
    assert (found["classification"], found["reason"]) == ("passes", "exit status 0")


def test_a_held_out_check_that_times_out_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(
            c, "api-held-out", argv=["sleep", "30"], timeout_seconds=1, feedback_pattern=None
        ),
    )
    code, document, text = prove(directory, capsys)
    found = checks(document)["api-held-out"]
    assert code == 1
    assert (found["classification"], found["reason"]) == ("wrong_reason", "no exit status")
    assert SECRET not in text


def test_a_symlink_in_the_directory_exits_two(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    (directory / "elsewhere").symlink_to(repo.root)
    code, _, text = prove(directory, capsys)
    assert code == 2
    assert "symlink" in text


def test_a_file_the_index_does_not_list_exits_two(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    (directory / "notes.txt").write_text("stray\n")
    code, _, text = prove(directory, capsys)
    assert code == 2
    assert "notes.txt" in text


def test_a_failure_after_the_handoff_loaded_exits_three(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    monkeypatch.setenv("PATH", os.devnull)
    code, _, text = prove(directory, capsys)
    assert code == 3
    assert "not a ready handoff" not in text


@pytest.mark.parametrize("name", ["TERM", "HUP"])
def test_a_stop_signal_removes_the_temporary_trees(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: c["checks"].append(
            command("stops", "sh", "-c", f"kill -{name} $PPID; sleep 30")
        ),
        touch=lambda d: _add_to_task(d, "stops"),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with pytest.raises(SystemExit):
        main(["prove", str(directory), "--runner", "local"])
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("adapter", ["document_build", "claim_map"])
def test_a_check_nothing_can_run_makes_the_handoff_not_ready(
    repo: Repo, capsys: pytest.CaptureFixture[str], adapter: str
) -> None:
    directory = prepared(repo)
    path = directory / "acceptance.json"
    document = json.loads(path.read_text())
    replace(document, "api-has-reach", adapter=adapter, argv=[])
    path.write_text(json.dumps(document))
    reindex(directory)
    code, _, text = prove(directory, capsys)
    assert code == 2
    assert "api-has-reach" in text
    assert adapter in text


def test_prove_warns_when_a_feedback_pattern_can_never_name_a_test(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, "held-out")
    _, _, text = prove(directory, capsys)
    assert "check api-held-out sets a feedback pattern, but no test name can be read" in text


def test_prove_does_not_warn_without_a_feedback_pattern(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, "held-out", acceptance=lambda c: replace(c, "api-held-out", feedback_pattern=None)
    )
    _, _, text = prove(directory, capsys)
    assert "no test name can be read" not in text

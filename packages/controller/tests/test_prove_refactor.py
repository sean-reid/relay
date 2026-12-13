import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from prove_support import command, prepared, replace
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main
from relay_domain.proof import SCOPING_FILE, ScopingRecord, Strength
from repo_fixture import Repo

runner = CliRunner()

SOURCE = (
    "import os\n"
    "import time\n\n\n"
    "def summary(items):\n"
    "    stamp = time.strftime('%H:%M:%S')\n"
    "    return f'{len(items)} items at {stamp}\\npid: {os.getpid()}'\n"
)
SOURCE_THAT_DIFFERS = SOURCE.replace("{len(items)} items", "{len(items)} entries")
REPLAY = [sys.executable, "checks/replay.py"]


def unflagged(directory: Path) -> None:
    path = directory / "run.yaml"
    text = path.read_text()
    assert "    refactor: true\n" in text
    path.write_text(text.replace("    refactor: true\n", "").replace('"1.1"', '"1.0"', 1))


def edit(**fields: Any) -> Callable[[dict[str, Any]], None]:
    def apply(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.1"
        replace(checks, "report-replay", argv=REPLAY, **fields)

    return apply


def prove(directory: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = main(["prove", str(directory), "--runner", "local", "--json"])
    return code, json.loads(capsys.readouterr().out)


def made(repo: Repo, source: str = SOURCE, **options: Any) -> Path:
    options.setdefault("acceptance", edit())
    return prepared(repo, "refactor", files={"src/report.py": source}, **options)


def test_a_refactor_held_by_a_passing_guard_is_a_guard_task(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo), capsys)
    task = document["tasks"][0]
    assert code == 0
    assert document["proven"] is True
    assert document["schema_version"] == "3.3"
    assert task["refactor"] is True
    assert task["strength"] == "guard"
    assert task["strength_reason"] == "behavior held by 1 regression guard"
    assert task["checks"][0]["classification"] == "passes"
    assert task["checks"][0]["ok"] is True


def test_the_same_task_without_the_flag_is_refused_before_it_is_proven(repo: Repo) -> None:
    files = {"src/report.py": SOURCE}
    with pytest.raises(AssertionError, match="has only regression guards"):
        prepared(repo, "refactor", acceptance=edit(), files=files, touch=unflagged)


def test_the_same_guard_without_the_flag_has_no_failing_sibling_and_stays_unproven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def plain(directory: Path) -> None:
        unflagged(directory)
        path = directory / "run.yaml"
        path.write_text(path.read_text().replace("[report-replay]", "[report-replay, report-ok]"))

    def with_a_plain_check(checks: dict[str, Any]) -> None:
        edit()(checks)
        checks["checks"].append(command("report-ok", "true", protected_paths=["tests/**"]))

    code, document = prove(made(repo, acceptance=with_a_plain_check, touch=plain), capsys)
    task = document["tasks"][0]
    assert code == 1
    assert document["schema_version"] == "3.0"
    assert "refactor" not in task
    assert task["strength"] == "unproven"
    guard = task["checks"][0]
    assert (guard["strength"], guard["ok"]) == ("unproven", False)
    assert guard["advice"] == "fix another check of the task so it fails now"


def test_a_flagged_task_with_no_guard_is_unproven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo, acceptance=edit(regression_guard=False)), capsys)
    task = document["tasks"][0]
    assert code == 1
    assert task["refactor"] is True
    assert task["strength"] == "unproven"
    assert task["checks"][0]["advice"].startswith("mark it a regression guard")


def test_normalize_makes_output_that_varies_between_runs_compare_equal(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo), capsys)
    assert code == 0
    assert document["tasks"][0]["checks"][0]["classification"] == "passes"


def test_without_known_diffs_the_process_id_is_a_difference(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo, acceptance=edit(known_diffs=[])), capsys)
    check = document["tasks"][0]["checks"][0]
    assert code == 1
    assert check["classification"] == "fails"
    assert check["advice"].startswith("drop regression_guard")


def test_without_normalize_the_timestamp_is_a_difference(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo, acceptance=edit(normalize=[])), capsys)
    check = document["tasks"][0]["checks"][0]
    assert code == 1
    assert check["classification"] == "fails"
    assert check["strength"] == "unproven"


def test_a_replay_that_differs_fails_the_check(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document = prove(made(repo, SOURCE_THAT_DIFFERS), capsys)
    task = document["tasks"][0]
    assert code == 1
    assert document["proven"] is False
    assert task["checks"][0]["classification"] == "fails"
    assert task["strength"] == "unproven"


def test_a_guard_beside_a_check_that_does_not_fail_still_leaves_a_refactor_unproven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def second(checks: dict[str, Any]) -> None:
        edit()(checks)
        checks["checks"].append(
            {**checks["checks"][0], "id": "report-plain", "regression_guard": False}
        )

    def both(directory: Path) -> None:
        path = directory / "run.yaml"
        path.write_text(
            path.read_text().replace("[report-replay]", "[report-replay, report-plain]")
        )

    code, document = prove(made(repo, acceptance=second, touch=both), capsys)
    assert code == 1
    assert document["tasks"][0]["strength"] == "unproven"


def test_a_refactor_scopes_without_allow_unproven_and_review_shows_the_flag(
    repo: Repo, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = made(repo)
    _, document = prove(directory, capsys)
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps(document))
    done = runner.invoke(app, ["scope", str(directory), "--proof", str(proof)])
    assert done.exit_code == 0, done.output
    record = ScopingRecord.model_validate_json((directory / SCOPING_FILE).read_text())
    assert record.schema_version == "1.3"
    assert record.proven is True
    assert record.tasks[0].refactor is True
    assert record.tasks[0].strength is Strength.GUARD
    done = runner.invoke(app, ["prepare", str(directory), "--repo", str(repo.root)])
    assert done.exit_code == 0, done.output
    done = runner.invoke(app, ["review", str(directory), "--repo", str(repo.root)])
    assert "refactor: behavior held by 1 guard" in done.output
    assert done.exit_code == 0
    assert "0 weak or unproven tasks" in done.output
    assert "--allow-unproven" not in done.output

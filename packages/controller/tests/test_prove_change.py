"""`relay-controller prove` on a change task: its guards beside a snapshot check that fails now."""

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
from repo_fixture import Repo

runner = CliRunner()
REPORT = "import pathlib\nfor row in pathlib.Path('rows.txt').read_text().splitlines():\n    print(row)\n"
ROWS = "alpha 1\nbeta 2\ngamma 3\n"
DIFF = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
NOTHING = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 2\n"
FILES = {"report.py": REPORT, "rows.txt": ROWS, "table.diff": DIFF}
GUARDED = ["report.py", "table.diff", "rows.txt"]


def edited(directory: Path) -> None:
    path = directory / "run.yaml"
    text = path.read_text().replace('"1.0"', '"1.5"', 1)
    text = text.replace(
        "acceptance_checks: [api-has-reach]",
        "acceptance_checks: [api-has-reach, api-guard]\n    change: true",
    )
    path.write_text(text)


def acceptance(checks: dict[str, Any]) -> None:
    checks["schema_version"] = "1.2"
    replace(
        checks,
        "api-has-reach",
        adapter="snapshot",
        argv=[sys.executable, "report.py"],
        expected_diff="table.diff",
        protected_paths=GUARDED,
    )
    checks["checks"].append(
        command("api-guard", "true", regression_guard=True, protected_paths=["tests/**"])
    )


def proved(repo: Repo, capsys: pytest.CaptureFixture[str], files: dict[str, str]) -> dict[str, Any]:
    touch: Callable[[Path], None] = edited
    directory = prepared(repo, acceptance=acceptance, files=files, touch=touch)
    main(["prove", str(directory), "--runner", "local", "--json"])
    tasks: dict[str, Any] = {t["id"]: t for t in json.loads(capsys.readouterr().out)["tasks"]}
    task: dict[str, Any] = tasks["api"]
    return task


def test_a_change_with_a_guard_and_a_snapshot_that_fails_now_is_proven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    task = proved(repo, capsys, FILES)
    checks = {check["id"]: check for check in task["checks"]}
    assert task["strength"] == "adequate"
    assert (checks["api-has-reach"]["classification"], checks["api-has-reach"]["ok"]) == (
        "fails",
        True,
    )
    assert (checks["api-guard"]["strength"], checks["api-guard"]["ok"]) == ("guard", True)


def test_a_change_whose_snapshot_does_not_fail_now_is_unproven_and_its_guard_with_it(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    task = proved(repo, capsys, FILES | {"table.diff": NOTHING})
    checks = {check["id"]: check for check in task["checks"]}
    assert task["strength"] == "unproven"
    assert task["strength_reason"] == "no snapshot check of the change fails now"
    assert checks["api-has-reach"]["ok"] is False
    assert checks["api-guard"]["ok"] is False
    assert checks["api-guard"]["advice"] == "fix another check of the task so it fails now"


def test_review_prints_the_level_of_a_change_the_way_it_prints_a_refactor(
    repo: Repo, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = prepared(repo, acceptance=acceptance, files=FILES, touch=edited)
    main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    tasks = [task for task in document["tasks"] if task["id"] == "api"]
    assert tasks[0]["strength"] == "adequate"
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps(document))
    done = runner.invoke(app, ["scope", str(directory), "--proof", str(proof), "--allow-unproven"])
    assert done.exit_code == 0, done.output
    done = runner.invoke(app, ["prepare", str(directory), "--repo", str(repo.root)])
    assert done.exit_code == 0, done.output
    done = runner.invoke(app, ["review", str(directory), "--repo", str(repo.root)])
    assert "change: 1 guard, snapshot of 2 lines, reviewed on acceptance" in done.output
    done = runner.invoke(app, ["review", str(directory), "--repo", str(repo.root), "--json"])
    shown = {item["id"]: item for item in json.loads(done.output)["tasks"]}
    assert (shown["api"]["change"], shown["api"]["snapshot_lines"]) == (True, 2)
    assert shown["cli"]["change"] is False


def test_blank_lines_of_an_expected_diff_are_not_counted_as_changes(
    repo: Repo, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    padded = FILES | {"table.diff": DIFF + "\n\n"}
    directory = prepared(repo, acceptance=acceptance, files=padded, touch=edited)
    main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps(document))
    done = runner.invoke(app, ["scope", str(directory), "--proof", str(proof), "--allow-unproven"])
    assert done.exit_code == 0, done.output
    done = runner.invoke(app, ["prepare", str(directory), "--repo", str(repo.root)])
    assert done.exit_code == 0, done.output
    done = runner.invoke(app, ["review", str(directory), "--repo", str(repo.root)])
    assert "snapshot of 2 lines" in done.output

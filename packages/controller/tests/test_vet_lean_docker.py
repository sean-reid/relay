"""Statements evaluated on instances by the real vet command in the real Lean image, then shown
by the real review screen."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner
from vet_lean_support import build

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_controller import vet_main
from relay_controller.environments import Sandboxes
from relay_controller.main import main as controller
from relay_domain.vetting import VETTING_FILE, VettingRecord
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]


def test_a_mis_formalized_statement_fails_its_instance_and_the_review_says_so(
    repo: Repo, tmp_path: Path, lean_sandboxes: Sandboxes, monkeypatch: pytest.MonkeyPatch
) -> None:
    lean_sandboxes.ready(["lean@4.36.0"])
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: lean_sandboxes)
    out = build(repo, tmp_path)
    assert controller(["vet", str(out)]) == 0
    record = VettingRecord.model_validate(json.loads((out / VETTING_FILE).read_text()))
    by_task = {item.task: item for item in record.statements}
    results = {task: [(i.args, i.result) for i in item.instances] for task, item in by_task.items()}
    assert results["odd-sum"] == [("0", "true"), ("5", "true"), ("12", "true")]
    assert results["off-by-one"] == [("0", "false"), ("4", "false")]
    assert results["namespaced"] == [("0", "true"), ("3", "true")]
    assert by_task["namespaced"].has_hypotheses
    assert not by_task["odd-sum"].has_hypotheses
    assert results["any-function"] == [("3", "undecidable")]
    assert by_task["odd-sum"].source == "The sum of the first n odd numbers is n squared."
    assert by_task["off-by-one"].source == "Adding the first n odd numbers gives n times n."
    assert all(item.evaluated for item in record.statements)

    assert prepare(out, repo.root).ready
    screen = CliRunner().invoke(app, ["review", str(out), "--repo", str(repo.root)]).output
    assert "STATEMENTS" in screen
    assert "task off-by-one" in screen
    assert "4  expected true, evaluates false, the statement may be mis-formalized" in screen
    assert "5  expected true, evaluates true" in screen
    assert "so true is the implication and also holds when they are false" in screen
    assert "3  expected true, evaluates undecidable" in screen

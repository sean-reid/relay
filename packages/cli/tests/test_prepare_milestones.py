import json
from pathlib import Path
from typing import Any

import yaml

from relay_cli.prepare import prepare
from repo_fixture import Repo

GROUPED: list[dict[str, Any]] = [
    {"id": "core", "title": "Core", "tasks": ["rust-implementation", "lean-proof"]},
    {"id": "docs", "title": "Docs", "tasks": ["documentation"], "depends_on": ["core"]},
]


def _with_milestones(handoff: Path, milestones: list[dict[str, Any]]) -> None:
    path = handoff / "run.yaml"
    data = yaml.safe_load(path.read_text())
    data["milestones"] = milestones
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_a_handoff_with_milestones_lists_them_in_both_reports(repo: Repo, handoff: Path) -> None:
    _with_milestones(handoff, GROUPED)
    result = prepare(handoff, repo.root)
    assert result.ready, result.problems
    report = json.loads((handoff / "preflight.json").read_text())
    assert report["run"]["milestones"] == [
        {"id": "core", "tasks": 2},
        {"id": "docs", "tasks": 1},
    ]
    assert "- Milestones: core (2 tasks), docs (1 task)\n" in (handoff / "preflight.md").read_text()


def test_a_handoff_without_milestones_reports_none(repo: Repo, handoff: Path) -> None:
    assert prepare(handoff, repo.root).ready
    assert "milestones" not in json.loads((handoff / "preflight.json").read_text())["run"]
    assert "Milestones" not in (handoff / "preflight.md").read_text()


def test_a_milestone_that_leaves_a_task_out_is_refused_by_name(repo: Repo, handoff: Path) -> None:
    _with_milestones(handoff, GROUPED[:1])
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert len(result.problems) == 1
    assert "tasks in no milestone: documentation" in result.problems[0]


def test_a_task_that_reaches_an_unrelated_milestone_is_refused_by_name(
    repo: Repo, handoff: Path
) -> None:
    _with_milestones(handoff, [GROUPED[0], GROUPED[1] | {"depends_on": []}])
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert (
        "task documentation in milestone docs depends on rust-implementation in milestone core, "
        "which docs does not depend on"
    ) in result.problems[0]

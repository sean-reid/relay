import re
from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, run_init, task
from test_init import origin as origin
from test_init_escalation import agentctl
from test_init_lean import CHECK_ANY, STATEMENT, proof_task

from relay_cli.prepare import prepare
from relay_domain.loading import load_yaml
from repo_fixture import Repo

TASKS = [task("api"), task("web", depends_on=["api"]), task("docs", depends_on=["web"])]
STACK = [
    {"id": "core", "title": "Core", "tasks": ["api"]},
    {"id": "ui", "title": "Interface", "tasks": ["web", "docs"]},
]


def _stack(*items: tuple[str, list[str]]) -> list[dict[str, Any]]:
    return [{"id": name, "title": name.title(), "tasks": held} for name, held in items]


def test_milestones_in_the_spec_are_written_as_a_hand_written_manifest_has_them(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=STACK)
    assert result.problems == []
    assert load_yaml((out / "run.yaml").read_text())["milestones"] == [
        {"id": "core", "title": "Core", "tasks": ["api"]},
        {"id": "ui", "title": "Interface", "tasks": ["web", "docs"], "depends_on": ["core"]},
    ]
    assert [m.id for m in manifest_of(out).milestones] == ["core", "ui"]


def test_a_spec_without_milestones_writes_none(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS)
    assert result.problems == []
    assert "milestones" not in (out / "run.yaml").read_text()


def test_a_stated_depends_on_is_kept(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("a"), task("b"), task("c")]
    stack = [
        {"id": "one", "title": "One", "tasks": ["a"]},
        {"id": "two", "title": "Two", "tasks": ["b"]},
        {"id": "three", "title": "Three", "tasks": ["c"], "depends_on": ["one"]},
    ]
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert result.problems == []
    assert [m.depends_on for m in manifest_of(out).milestones] == [(), (), ("one",)]


@pytest.mark.parametrize(
    ("milestones", "named"),
    [
        (
            _stack(("core", ["api", "ghost"]), ("ui", ["web", "docs"])),
            "milestone core names the unknown task ghost",
        ),
        (
            _stack(("core", ["api", "web"]), ("ui", ["web", "docs"])),
            "task web is in milestones core and ui",
        ),
        (_stack(("core", ["api", "web", "docs"]), ("ui", [])), "milestone ui has no tasks"),
        (
            _stack(("core", ["api"]), ("core", ["web", "docs"])),
            "milestone core is listed twice",
        ),
        (
            _stack(("ui", ["web", "docs"]), ("core", ["api"])),
            "task web in milestone ui depends on api in the later milestone core",
        ),
        (
            _stack(("core", ["api", "web"])),
            "task docs is in no milestone, and every task needs one when milestones are listed",
        ),
        (
            _stack(("core", ["api", "api", "web", "docs"])),
            "milestone core lists the task api twice",
        ),
        (
            [{"id": "a", "title": "A", "tasks": ["api", "web", "docs"], "depends_on": ["nope"]}],
            "milestone a depends on the unknown milestone nope",
        ),
        (
            [{"id": "a", "title": "A", "tasks": ["api", "web", "docs"], "depends_on": ["a"]}],
            "milestone a depends on a, which is not listed before it",
        ),
        (
            [{"id": "a", "title": "x" * 121, "tasks": ["api", "web", "docs"]}],
            "title",
        ),
    ],
)
def test_a_milestone_that_does_not_fit_the_tasks_is_refused(
    origin: Repo, tmp_path: Path, milestones: list[dict[str, Any]], named: str
) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=milestones)
    assert any(named in problem for problem in result.problems), result.problems
    assert not out.exists()


def test_a_later_milestone_dependency_is_one_problem_per_task(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(
        tmp_path, origin, tasks=TASKS, milestones=_stack(("ui", ["web", "docs"]), ("core", ["api"]))
    )
    (problem,) = result.problems
    assert problem.endswith("task web in milestone ui depends on api in the later milestone core")


def test_the_help_describes_the_milestones_field() -> None:
    flat = re.sub(r"[\s│]+", " ", re.sub(r"\x1b\[[0-9;]*m", "", agentctl("init", "--help")[1]))
    assert "A top-level milestones list (id, title, tasks, and optionally depends_on)" in flat


def test_the_review_screen_shows_each_milestone_of_an_init_handoff(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=STACK)
    assert result.problems == []
    assert prepare(out, origin.root).ready
    code, screen = agentctl("review", str(out), "--repo", str(origin.root))
    flat = re.sub(r"[\s│]+", " ", screen)
    assert code == 0, screen
    assert "2 milestones" in flat
    assert "milestone core (Core): api" in flat
    assert "milestone ui (Interface): web, docs, after core" in flat


def test_four_proofs_in_two_milestones_go_through_prepare(origin: Repo, tmp_path: Path) -> None:
    names = ("one", "two", "three", "four")
    for name in names:
        origin.write(f"Proofs/{name}.lean", STATEMENT)
    origin.commit("add the statements")
    tasks = [
        proof_task(name, proof_file=f"Proofs/{name}.lean")
        | ({"depends_on": ["one", "two"]} if name in ("three", "four") else {})
        for name in names
    ]
    stack = _stack(("base", ["one", "two"]), ("top", ["three", "four"]))
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack, checks=[CHECK_ANY])
    assert result.problems == []
    assert [(m.id, m.tasks, m.depends_on) for m in manifest_of(out).milestones] == [
        ("base", ("one", "two"), ()),
        ("top", ("three", "four"), ("base",)),
    ]
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready

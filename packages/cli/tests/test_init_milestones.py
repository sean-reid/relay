import re
from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, run_init, task
from test_init import origin as origin
from test_init_escalation import agentctl
from test_init_lean import CHECK_ANY, STATEMENT, proof_task

from relay_cli.prepare import prepare
from relay_controller.prove_handoff import load_handoff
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
            "milestones.0.title: String should have at most 120 characters",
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


CANNOT_PUBLISH = "a run with milestones cannot be published yet"


def _flat(text: str) -> str:
    return re.sub(r"[\s│]+", " ", text)


def test_an_unknown_task_dependency_beside_milestones_is_a_problem_not_a_crash(
    origin: Repo, tmp_path: Path
) -> None:
    tasks = [task("api"), task("web", depends_on=["ghost"]), task("docs")]
    stack = _stack(("core", ["api"]), ("ui", ["web", "docs"]))
    _, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert any("task web depends on the unknown task ghost" in p for p in result.problems)


def test_milestones_give_a_warning_in_init_prepare_and_review(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=STACK)
    assert any(CANNOT_PUBLISH in w for w in result.warnings), result.warnings
    prepared = prepare(out, origin.root)
    assert any(CANNOT_PUBLISH in w for w in prepared.warnings)
    code, screen = agentctl("review", str(out), "--repo", str(origin.root))
    assert code == 0
    assert CANNOT_PUBLISH in _flat(screen)


def test_a_spec_without_milestones_gives_no_publish_warning(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=TASKS)
    assert not any("milestones" in w for w in result.warnings)


def test_an_empty_milestones_list_is_the_same_as_none(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=[])
    assert result.problems == []
    assert "milestones" not in (out / "run.yaml").read_text()


def _chain(count: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    tasks = [task(f"t{index}") for index in range(count)]
    return tasks, _stack(*((f"m{index}", [f"t{index}"]) for index in range(count)))


def test_sixty_four_milestones_are_accepted(origin: Repo, tmp_path: Path) -> None:
    tasks, stack = _chain(64)
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert result.problems == []
    assert len(manifest_of(out).milestones) == 64


def test_sixty_five_milestones_are_refused(origin: Repo, tmp_path: Path) -> None:
    tasks, stack = _chain(65)
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert result.problems
    assert not out.exists()


def _depends(out: Path) -> dict[str, tuple[str, ...]]:
    return {m.id: m.depends_on for m in manifest_of(out).milestones}


def test_a_diamond_gives_each_milestone_the_ones_it_needs(origin: Repo, tmp_path: Path) -> None:
    tasks = [
        task("a"),
        task("b", depends_on=["a"]),
        task("c", depends_on=["a"]),
        task("d", depends_on=["b", "c"]),
    ]
    stack = _stack(("m1", ["a"]), ("m2", ["b"]), ("m3", ["c"]), ("m4", ["d"]))
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert result.problems == []
    assert _depends(out) == {"m1": (), "m2": ("m1",), "m3": ("m1",), "m4": ("m2", "m3")}


def test_a_dependency_two_milestones_back_is_accepted(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("x"), task("y"), task("z", depends_on=["x"])]
    stack = _stack(("m1", ["x"]), ("m2", ["y"]), ("m3", ["z"]))
    out, result = run_init(tmp_path, origin, tasks=tasks, milestones=stack)
    assert result.problems == []
    assert _depends(out)["m3"] == ("m1",)


def test_a_stated_depends_on_that_repeats_a_derived_one_is_written_once(
    origin: Repo, tmp_path: Path
) -> None:
    stack = [STACK[0], STACK[1] | {"depends_on": ["core"]}]
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=stack)
    assert result.problems == []
    assert _depends(out)["ui"] == ("core",)


def test_a_stated_depends_on_naming_a_later_milestone_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    stack = [STACK[0] | {"depends_on": ["ui"]}, STACK[1]]
    _, result = run_init(tmp_path, origin, tasks=TASKS, milestones=stack)
    assert any(
        p.endswith("milestone core depends on ui, which is not listed before it")
        for p in result.problems
    ), result.problems


def test_an_init_handoff_with_milestones_loads_for_the_controller(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=TASKS, milestones=STACK)
    assert result.problems == []
    assert prepare(out, origin.root).ready
    assert load_handoff(out).manifest.milestones == manifest_of(out).milestones

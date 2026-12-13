from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_domain.milestones import (
    MAX_MILESTONES,
    Milestone,
    in_dependency_order,
    milestone_of,
    workable,
)

HANDOFFS = Path(__file__).resolve().parents[3] / "fixtures" / "handoffs"
EARLIER_HASHES = {
    "finite-model-demo": "92bec1d26c088b97a623b81d90e2caf4bb3dc33178f808ed3b32bb91f4c54e7d",
    "go-module": "fc19bab0175832ecbc23414f7b2b37647394986f6e6287ec456878a8b15d8117",
    "held-out": "efdcda922e8592d0cd12399de35f5497b4fd149e729539e76dc72b0e029d51a5",
    "lean-proof": "049386dd48624cbeb8750e5dfdbd1507b5b00bf3a85d5d04934a76deda838e56",
    "local-slice": "8e717ad5f85eea00ce9b4cbd2300a23a302ce10171c7ecbd6a901b661c98ed53",
    "rust-crate": "928579296b995b9f4a2869d6186fddc59c847263ca95facd8f0e0a9ea645cbc2",
    "typescript-module": "36992890d9c50efc26b32ff04667001f80bd249dcab3ae44bc94bf82f12d1baf",
}


def _milestone(name: str, tasks: list[str], after: list[str] | None = None) -> dict[str, Any]:
    return {"id": name, "title": f"Milestone {name}", "tasks": tasks, "depends_on": after or []}


def _grouped(run_data: dict[str, Any], *milestones: dict[str, Any]) -> dict[str, Any]:
    run_data["milestones"] = list(milestones)
    return run_data


def _split(run_data: dict[str, Any]) -> dict[str, Any]:
    return _grouped(
        run_data,
        _milestone("core", ["rust-implementation", "lean-proof"]),
        _milestone("docs", ["documentation"], ["core"]),
    )


@pytest.mark.parametrize("handoff", sorted(EARLIER_HASHES))
def test_every_handoff_loads_and_hashes_as_before_milestones_existed(handoff: str) -> None:
    data = yaml.safe_load((HANDOFFS / handoff / "run.yaml").read_text())
    manifest = RunManifest.model_validate(data)
    assert manifest.milestones == ()
    assert manifest_hash(manifest) == EARLIER_HASHES[handoff]
    assert "milestones" not in manifest.model_dump(mode="json")


NEWER = {"refactor", "split-slice"}


def test_every_handoff_in_the_fixtures_is_covered() -> None:
    assert {path.parent.name for path in HANDOFFS.glob("*/run.yaml")} == set(EARLIER_HASHES) | NEWER


def test_a_manifest_with_milestones_round_trips_and_hashes_differently(
    run_data: dict[str, Any],
) -> None:
    plain = RunManifest.model_validate(run_data)
    manifest = RunManifest.model_validate(_split(run_data))
    assert [item.id for item in manifest.milestones] == ["core", "docs"]
    again = RunManifest.model_validate_json(manifest.model_dump_json())
    assert again == manifest
    assert manifest_hash(manifest) != manifest_hash(plain)


def _empty_tasks(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["tasks"] = []


def _long_title(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["title"] = "x" * 121


def _blank_title(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["title"] = ""


def _two_line_title(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["title"] = "one\ntwo"


def _bad_id(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["id"] = "Core Part"


def _task_listed_twice(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["tasks"].append("lean-proof")


def _task_in_two(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["tasks"].append("lean-proof")


def _task_in_none(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["tasks"] = ["rust-implementation"]


def _unknown_task(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["tasks"].append("ghost")


def _duplicate_id(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1].update(id="core", depends_on=[])


def _unknown_dependency(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["depends_on"] = ["ghost"]


def _self_dependency(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["depends_on"] = ["docs"]


def _dependency_twice(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["depends_on"] = ["core", "core"]


def _cycle(data: dict[str, Any]) -> None:
    _split(data)["milestones"][0]["depends_on"] = ["docs"]


def _task_reaches_an_unrelated_milestone(data: dict[str, Any]) -> None:
    _split(data)["milestones"][1]["depends_on"] = []


def _task_reaches_a_later_milestone(data: dict[str, Any]) -> None:
    _grouped(
        data,
        _milestone("core", ["rust-implementation"]),
        _milestone("proofs", ["lean-proof"], ["core"]),
        _milestone("docs", ["documentation"], ["proofs"]),
    )
    data["tasks"][0]["depends_on"] = ["lean-proof"]


def _too_many(data: dict[str, Any]) -> None:
    _split(data)["milestones"] = [
        _milestone(f"m{number}", ["documentation"]) for number in range(MAX_MILESTONES + 1)
    ]


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_empty_tasks, "at least 1 item"),
        (_long_title, "at most 120"),
        (_blank_title, "at least 1 character"),
        (_two_line_title, "match pattern"),
        (_bad_id, "match pattern"),
        (_task_listed_twice, "milestone core lists a task twice"),
        (_task_in_two, "task lean-proof is in milestones core and docs"),
        (_task_in_none, "tasks in no milestone: lean-proof"),
        (_unknown_task, "milestone docs names unknown tasks: ghost"),
        (_duplicate_id, "duplicate milestone ids: core"),
        (_unknown_dependency, "milestone docs depends on unknown milestones: ghost"),
        (_self_dependency, "milestone docs depends on itself"),
        (_dependency_twice, "milestone docs lists a dependency twice"),
        (_cycle, "cycle: core -> docs -> core"),
        (
            _task_reaches_an_unrelated_milestone,
            "task documentation in milestone docs depends on rust-implementation in milestone "
            "core, which docs does not depend on",
        ),
        (
            _task_reaches_a_later_milestone,
            "task rust-implementation in milestone core depends on lean-proof in milestone "
            "proofs, which core does not depend on",
        ),
        (_too_many, "at most 64"),
    ],
)
def test_a_bad_milestones_section_is_refused_by_name(
    run_data: dict[str, Any], edit: Any, message: str
) -> None:
    edit(run_data)
    with pytest.raises(ValidationError, match=message):
        RunManifest.model_validate(run_data)


def test_a_task_may_depend_on_a_milestone_two_steps_back(run_data: dict[str, Any]) -> None:
    _grouped(
        run_data,
        _milestone("core", ["rust-implementation"]),
        _milestone("proofs", ["lean-proof"], ["core"]),
        _milestone("docs", ["documentation"], ["proofs"]),
    )
    manifest = RunManifest.model_validate(run_data)
    assert manifest.task("documentation").depends_on == ("rust-implementation", "lean-proof")
    assert milestone_of(manifest.milestones, "documentation") == manifest.milestones[2]


def test_the_largest_allowed_number_of_milestones_loads(run_data: dict[str, Any]) -> None:
    template = next(task for task in run_data["tasks"] if task["id"] == "documentation")
    names = [f"step-{number}" for number in range(MAX_MILESTONES)]
    run_data["tasks"] = [
        template | {"id": name, "depends_on": [], "model_budget_usd": "0.01"} for name in names
    ]
    run_data["milestones"] = [_milestone(name, [name]) for name in names]
    assert len(RunManifest.model_validate(run_data).milestones) == MAX_MILESTONES


def _m(name: str, *after: str) -> Milestone:
    return Milestone(id=name, title=name, tasks=(f"t-{name}",), depends_on=after)


def test_the_milestone_of_a_task_is_found_or_none() -> None:
    items = (_m("a"), _m("b", "a"))
    assert milestone_of(items, "t-b") == items[1]
    assert milestone_of(items, "t-z") is None
    assert milestone_of((), "t-a") is None


def test_dependency_order_keeps_the_given_order_among_independents() -> None:
    a, b, c, d = _m("a"), _m("b"), _m("c", "a", "b"), _m("d")
    assert in_dependency_order((a, b, c, d)) == (a, b, c, d)
    assert in_dependency_order((c, d, b, a)) == (d, b, a, c)
    assert in_dependency_order(()) == ()


def test_dependency_order_refuses_a_cycle() -> None:
    with pytest.raises(ValueError, match="cannot be put in order"):
        in_dependency_order((_m("a", "b"), _m("b", "a")))


def test_workable_milestones_wait_for_what_they_depend_on() -> None:
    a, b, c, d = _m("a"), _m("b"), _m("c", "a", "b"), _m("d", "c")
    items = (a, b, c, d)
    assert workable(items, set()) == (a, b)
    assert workable(items, {"a"}) == (b,)
    assert workable(items, {"a", "b"}) == (c,)
    assert workable(items, {"a", "b", "c"}) == (d,)
    assert workable(items, {"a", "b", "c", "d"}) == ()
    assert workable(items, {"b", "ghost"}) == (a,)
    assert workable((), set()) == ()

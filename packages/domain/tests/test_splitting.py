from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.events import Actor, ActorKind
from relay_domain.handoff_notes import AttachedNotes, protect
from relay_domain.manifest import Task
from relay_domain.notes import Note, NoteKind, NoteOrigin, NoteStatus, OriginKind
from relay_domain.splitting import SplitPlan, budget_problem, split_problems, sub_tasks

COMMAND = {
    "adapter": "command",
    "version": 1,
    "environment": "shell@project",
    "timeout_seconds": 30,
}
APPROVED = AcceptanceManifest.model_validate(
    {
        "schema_version": "1.0",
        "checks": [{"id": "all-done", "argv": ["true"], **COMMAND}],
    }
)
PARENT = Task.model_validate(
    {
        "id": "api",
        "kind": "code",
        "depends_on": ["base"],
        "environment": "shell@project",
        "goal": "Do the whole thing.",
        "writable_paths": ["src/**"],
        "model_budget_usd": "2.00",
        "route_policy": "standard-code@1",
        "acceptance_checks": ["all-done"],
        "may_split": True,
    }
)


def plan(**changes: Any) -> SplitPlan:
    found: dict[str, Any] = {
        "parent": "api",
        "summary": "two parts and a join",
        "tasks": [
            {
                "id": "left",
                "goal": "Do the left part.",
                "writable_paths": ["src/left/**"],
                "added_check": {"id": "left-done", "argv": ["true"], **COMMAND},
            },
            {
                "id": "right",
                "goal": "Do the right part.",
                "writable_paths": ["src/right.txt"],
                "added_check": {"id": "right-done", "argv": ["true"], **COMMAND},
            },
            {
                "id": "join",
                "goal": "Join them.",
                "writable_paths": ["src/**"],
                "depends_on": ["left", "right"],
                "approved_checks": ["all-done"],
            },
        ],
    }
    found.update(changes)
    return SplitPlan.model_validate(found)


def problems(
    candidate: SplitPlan,
    taken: tuple[str, ...] = ("api", "base"),
    checks: tuple[str, ...] = (),
    owner_approves: bool = False,
) -> list[str]:
    return split_problems(PARENT, candidate, APPROVED, taken, checks, owner_approves)


def edit(index: int, **changes: Any) -> SplitPlan:
    tasks = plan().model_dump(mode="json")["tasks"]
    tasks[index].update(changes)
    return plan(tasks=tasks)


def test_a_plan_inside_the_task_has_no_problems() -> None:
    assert problems(plan()) == []


def test_every_approved_check_must_sit_on_the_final_sub_task() -> None:
    (found,) = problems(edit(2, approved_checks=[]))
    assert "drops the approved checks all-done" in found


def test_an_approved_check_may_not_sit_on_an_earlier_sub_task() -> None:
    found = problems(edit(0, approved_checks=["all-done"]))
    assert any("carries approved checks" in each for each in found)


def test_the_final_sub_task_must_wait_for_every_other() -> None:
    (found,) = problems(edit(2, depends_on=["left"]))
    assert "does not wait for right" in found


def test_a_sub_task_may_not_write_outside_the_tasks_paths() -> None:
    (found,) = problems(edit(1, writable_paths=["docs/**"]))
    assert "may write docs/**, outside the task's paths" in found


def test_a_narrower_pattern_is_inside_a_wider_one() -> None:
    assert problems(edit(1, writable_paths=["src/a/**", "src/b.txt"])) == []


def test_an_added_check_may_not_reuse_an_approved_id() -> None:
    check = {"id": "all-done", "argv": ["true"], **COMMAND}
    (found,) = problems(edit(0, added_check=check))
    assert "all-done, which is already in use" in found


def test_an_added_check_must_be_a_plain_command_check() -> None:
    check = {"id": "left-done", "argv": ["true"], "protected_paths": ["src/**"], **COMMAND}
    (found,) = problems(edit(0, added_check=check))
    assert "not a plain command check" in found


def test_a_sub_task_before_the_join_needs_its_own_check() -> None:
    (found,) = problems(edit(0, added_check=None))
    assert "sub-task left has no check of its own" in found


def test_a_sub_task_name_in_use_is_refused() -> None:
    found = problems(plan(), taken=("api-left",))
    assert any("api-left" in each for each in found)


def test_a_decision_that_changes_the_budget_goes_to_the_owner() -> None:
    decision = {
        "summary": "Spend 9.00 on it.",
        "rationale": "It is larger than it looked.",
        "changes_scope": False,
        "changes_theorem_meaning": False,
        "changes_budget": True,
    }
    found = problems(plan(proposed_decisions=[decision]))
    assert found == ["the plan proposes: Spend 9.00 on it."]


def test_a_plan_for_another_task_is_refused() -> None:
    assert any("is for task other" in each for each in problems(plan(parent="other")))


def test_a_plan_names_its_steps_once_and_in_order() -> None:
    tasks = plan().model_dump(mode="json")["tasks"]
    with pytest.raises(ValidationError, match="twice"):
        plan(tasks=[tasks[0], tasks[0]])
    tasks[0]["depends_on"] = ["join"]
    with pytest.raises(ValidationError, match="do not come before"):
        plan(tasks=tasks)


def test_the_sub_tasks_split_the_budget_and_the_first_wait_for_what_the_task_did() -> None:
    left, right, join = sub_tasks(PARENT, plan(budget_usd="1.50"))
    assert left.depends_on == right.depends_on == ("base",)
    assert join.depends_on == ("api-left", "api-right")
    assert join.acceptance_checks == ("all-done",)
    assert left.acceptance_checks == ("left-done",)
    assert {item.model_budget_usd for item in (left, right, join)} == {Decimal("0.50")}
    assert not any(item.may_split for item in (left, right, join))


def test_a_plan_has_no_sub_tasks_until_it_has_a_budget() -> None:
    with pytest.raises(ValueError, match="no budget"):
        sub_tasks(PARENT, plan())


def test_a_share_rounds_down_to_the_cent() -> None:
    pieces = sub_tasks(PARENT, plan(budget_usd="1.00"))
    assert {item.model_budget_usd for item in pieces} == {Decimal("0.33")}


def test_an_added_check_may_not_reuse_the_id_of_one_another_plan_added() -> None:
    (found,) = problems(plan(), checks=("left-done",))
    assert "left-done, which is already in use" in found


def test_a_goal_or_summary_of_spaces_is_refused() -> None:
    tasks = plan().model_dump(mode="json")["tasks"]
    tasks[0]["goal"] = "   "
    with pytest.raises(ValidationError, match="has a goal"):
        plan(tasks=tasks)
    with pytest.raises(ValidationError, match="has a summary"):
        plan(summary=" ")


def test_a_path_outside_the_task_and_a_decision_are_for_the_owner_to_allow() -> None:
    decision = {
        "summary": "Touch the notes.",
        "rationale": "The join needs them.",
        "changes_scope": True,
        "changes_theorem_meaning": False,
        "changes_budget": False,
    }
    wider = edit(1, writable_paths=["docs/**"]).model_copy(
        update={"proposed_decisions": plan(proposed_decisions=[decision]).proposed_decisions}
    )
    assert len(problems(wider)) == 2
    assert problems(wider, owner_approves=True) == []


def test_the_owner_cannot_allow_a_plan_that_drops_an_approved_check() -> None:
    assert problems(edit(2, approved_checks=[]), owner_approves=True) != []


def test_a_budget_with_no_cent_for_each_sub_task_is_refused() -> None:
    found = budget_problem(Decimal("0.02"), plan(), None)
    assert found is not None
    assert "too little" in found
    assert budget_problem(Decimal("2.00"), plan(), None) is None


def test_a_share_under_the_first_request_of_the_route_is_refused() -> None:
    found = budget_problem(Decimal("1.00"), plan(), 350_000_000)
    assert found is not None
    assert "would get 0.33, under the 0.35" in found
    assert budget_problem(Decimal("1.50"), plan(), 350_000_000) is None


def test_the_sub_tasks_of_a_refactor_are_refactors() -> None:
    parent = PARENT.model_copy(update={"refactor": True})
    pieces = sub_tasks(parent, plan(budget_usd="1.50"))
    assert all(item.refactor for item in pieces)
    assert not any(item.refactor for item in sub_tasks(PARENT, plan(budget_usd="1.50")))


def test_a_narrow_note_on_the_approved_checks_does_not_stop_a_plan() -> None:
    now = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    narrow = Note(
        id="n-00000001",
        text="src/billing/**",
        kind=NoteKind.NARROW,
        status=NoteStatus.ACTIVE,
        origin=NoteOrigin(kind=OriginKind.OWNER),
        created_at=now,
        updated_at=now,
        accepted_by=Actor(kind=ActorKind.OWNER, id="owner"),
    )
    protected = protect(APPROVED, AttachedNotes(repository="owner/repo", notes=(narrow,)))
    assert protected.checks[0].protected_paths == ("src/billing/**",)
    assert split_problems(PARENT, plan(), protected, ("api", "base")) == []

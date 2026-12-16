"""Which plans of an earlier run's split tasks a new run splits by."""

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from relay_domain.catalog import load_catalog
from relay_domain.funding import first_request_nanos
from relay_domain.manifest import Task
from relay_domain.money import format_usd
from relay_domain.splitting import SplitPlan, budget_problem, split_problems
from relay_store.plans import added_of, every_task

if TYPE_CHECKING:
    from relay_store.carry import Handoff


def extended(handoff: "Handoff", plans: Mapping[str, SplitPlan]) -> "Handoff":
    """The handoff with the sub-tasks of `plans` after the tasks they split, and the checks the
    plans add."""
    if not plans:
        return handoff
    added = added_of(handoff.manifest, handoff.acceptance, dict(plans))
    return replace(
        handoff,
        manifest=handoff.manifest.model_copy(
            update={"tasks": every_task(handoff.manifest, dict(plans))}
        ),
        acceptance=handoff.acceptance.model_copy(
            update={"checks": (*handoff.acceptance.checks, *added.values())}
        ),
    )


def plan_problems(task: Task, plan: SplitPlan, handoff: "Handoff", taken: set[str]) -> list[str]:
    """Why a new run may not split `task` by `plan`: the plan must hold inside the task as the new
    run has it, with no help from the owner, and the budget it was accepted with must fit."""
    if not task.may_split:
        return ["the task may not be split"]
    found = split_problems(task, plan, handoff.acceptance, taken)
    if plan.budget_usd is None:
        found.append("the plan has no budget")
    elif plan.budget_usd > task.model_budget_usd:
        found.append(
            f"the task's budget is now less than the ${format_usd(plan.budget_usd)} the plan shares"
        )
    elif not found:
        least = first_request_nanos(str(task.route_policy), load_catalog())
        if over := budget_problem(plan.budget_usd, plan, least):
            found.append(over)
    return found

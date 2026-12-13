"""A plan that splits a task too big for one attempt into ordered sub-tasks, and what it may do."""

from collections.abc import Collection
from decimal import ROUND_DOWN, Decimal
from typing import Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.base import Contract
from relay_domain.identifiers import RelativeGlob, Slug, glob_covers
from relay_domain.manifest import Task, TaskKind
from relay_domain.results import ProposedDecision

MAX_SUB_TASKS = 8
MAX_ID_CHARS = 63
CENT = Decimal("0.01")


class SubTask(Contract):
    """One step of a plan. The last step of a plan is its join, the only one that may carry the
    parent's approved checks; every other step proves itself by a check the plan adds."""

    id: Slug
    goal: str = Field(min_length=1)
    writable_paths: tuple[RelativeGlob, ...] = Field(min_length=1)
    depends_on: tuple[Slug, ...] = ()
    approved_checks: tuple[Slug, ...] = ()
    added_check: CheckDefinition | None = None


class SplitPlan(Contract):
    """What a planning attempt returns: sub-tasks in order, with the decisions it raises."""

    parent: Slug
    summary: str = Field(min_length=1)
    tasks: tuple[SubTask, ...] = Field(min_length=2, max_length=MAX_SUB_TASKS)
    proposed_decisions: tuple[ProposedDecision, ...] = ()

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("a plan names a sub-task twice")
        for position, task in enumerate(self.tasks):
            unknown = sorted(set(task.depends_on) - set(ids[:position]))
            if unknown:
                raise ValueError(
                    f"sub-task {task.id} depends on {', '.join(unknown)}, which do not come before it"
                )
        return self

    @property
    def join(self) -> SubTask:
        return self.tasks[-1]

    def task_id(self, sub: SubTask) -> str:
        return f"{self.parent}-{sub.id}"

    @property
    def needs_owner(self) -> bool:
        return any(
            item.changes_scope or item.changes_theorem_meaning or item.changes_budget
            for item in self.proposed_decisions
        )


def _inside(patterns: tuple[str, ...], pattern: str) -> bool:
    return any(each == pattern or glob_covers(each, pattern) for each in patterns)


def _reaches(plan: SplitPlan, sub: SubTask) -> set[str]:
    found: set[str] = set()
    pending = list(sub.depends_on)
    by_id = {task.id: task for task in plan.tasks}
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending += by_id[name].depends_on
    return found


def split_problems(
    parent: Task, plan: SplitPlan, approved: AcceptanceManifest, taken: Collection[str]
) -> list[str]:
    """Why a plan may not run as it stands. Empty means it stays inside the parent's paths and
    budget, every approved check of the parent sits on the final sub-task, and the checks it adds
    are extra gates only. `taken` holds the task ids the run already uses."""
    problems: list[str] = []
    if plan.parent != parent.id:
        problems.append(f"the plan is for task {plan.parent}, not {parent.id}")
    join = plan.join
    wanted = set(parent.acceptance_checks)
    approved_ids = {check.id for check in approved.checks}
    if lost := sorted(wanted - set(join.approved_checks)):
        problems.append(f"the final sub-task {join.id} drops the approved checks {', '.join(lost)}")
    if foreign := sorted(set(join.approved_checks) - wanted):
        problems.append(
            f"the final sub-task {join.id} names checks {', '.join(foreign)}, which are not the task's"
        )
    if unjoined := sorted({task.id for task in plan.tasks[:-1]} - _reaches(plan, join)):
        problems.append(f"the final sub-task {join.id} does not wait for {', '.join(unjoined)}")
    added = [task.added_check for task in plan.tasks if task.added_check is not None]
    seen: set[str] = set()
    for task in plan.tasks:
        name = plan.task_id(task)
        if len(name) > MAX_ID_CHARS or name in taken:
            problems.append(
                f"sub-task {task.id} would be named {name}, which is too long or in use"
            )
        if task is not join and task.approved_checks:
            problems.append(
                f"sub-task {task.id} carries approved checks, which belong to {join.id}"
            )
        if task is not join and task.added_check is None:
            problems.append(f"sub-task {task.id} has no check of its own")
        for pattern in task.writable_paths:
            if not _inside(parent.writable_paths, pattern):
                problems.append(f"sub-task {task.id} may write {pattern}, outside the task's paths")
    for check in added:
        if check.id in approved_ids or check.id in seen:
            problems.append(f"the plan adds a check named {check.id}, which is already in use")
        seen.add(check.id)
        if check.adapter is not CheckAdapter.COMMAND or check.held_out or check.protected_paths:
            problems.append(f"the plan adds check {check.id}, which is not a plain command check")
        if check.environment != parent.environment:
            problems.append(f"the plan adds check {check.id} in another environment")
    for item in plan.proposed_decisions:
        if item.changes_scope or item.changes_theorem_meaning or item.changes_budget:
            problems.append(f"the plan proposes: {item.summary}")
    return problems


def sub_tasks(parent: Task, plan: SplitPlan) -> tuple[Task, ...]:
    """The tasks a plan stands for. Each takes an equal part of the parent's budget, so together
    they cost what the parent was approved for, and the plan's first steps wait for what the
    parent waited for."""
    share = (parent.model_budget_usd / len(plan.tasks)).quantize(CENT, rounding=ROUND_DOWN)
    names = {sub.id: plan.task_id(sub) for sub in plan.tasks}
    return tuple(
        Task(
            id=plan.task_id(sub),
            kind=TaskKind.CODE,
            change_type=parent.change_type,
            depends_on=tuple(names[name] for name in sub.depends_on) or parent.depends_on,
            environment=parent.environment,
            goal=sub.goal,
            writable_paths=sub.writable_paths,
            model_budget_usd=share,
            route_policy=parent.route_policy,
            acceptance_checks=(
                *sub.approved_checks,
                *((sub.added_check.id,) if sub.added_check else ()),
            ),
        )
        for sub in plan.tasks
    )


def added_checks(plan: SplitPlan) -> dict[str, CheckDefinition]:
    return {task.added_check.id: task.added_check for task in plan.tasks if task.added_check}

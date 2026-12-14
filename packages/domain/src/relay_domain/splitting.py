"""A plan that splits a code or proof task too big for one attempt into ordered sub-tasks, and what it may do."""

from collections.abc import Collection, Sequence
from decimal import ROUND_DOWN, Decimal
from typing import Any, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.base import Contract
from relay_domain.identifiers import RelativeGlob, Slug, glob_covers, may_write
from relay_domain.lean_checks import PROOF_SUFFIXES
from relay_domain.lemmas import DerivedLemma, Lemma, derive_lemma, inherited
from relay_domain.manifest import Task, TaskKind
from relay_domain.money import format_usd, from_nanos, to_nanos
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
    lemma: Lemma | None = Field(
        default=None,
        description="For a Lean task: the lemma this step proves, which its checks pin.",
    )

    @model_serializer(mode="wrap")
    def _omit_no_lemma(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A step without a lemma serializes as it did before the field existed."""
        data: dict[str, Any] = handler(self)
        if data.get("lemma") is None:
            data.pop("lemma", None)
        return data

    @field_validator("goal")
    @classmethod
    def _goal_says_something(cls, goal: str) -> str:
        if not goal.strip():
            raise ValueError("a sub-task has a goal")
        return goal


class SplitPlan(Contract):
    """What a planning attempt returns: sub-tasks in order, with the decisions it raises.

    `budget_usd` is what the controller sets when it accepts the plan: the parent's budget less
    what its attempts used, which the sub-tasks share. A worker's own value is replaced.
    """

    parent: Slug
    summary: str = Field(min_length=1)
    budget_usd: Decimal | None = None
    tasks: tuple[SubTask, ...] = Field(min_length=2, max_length=MAX_SUB_TASKS)
    proposed_decisions: tuple[ProposedDecision, ...] = ()

    @field_validator("summary")
    @classmethod
    def _summary_says_something(cls, summary: str) -> str:
        if not summary.strip():
            raise ValueError("a plan has a summary")
        return summary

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


def share_of(budget: Decimal, plan: SplitPlan) -> Decimal:
    """What each sub-task of `plan` may spend of `budget`, rounded down to the cent."""
    return (budget / len(plan.tasks)).quantize(CENT, rounding=ROUND_DOWN)


def budget_problem(remaining: Decimal, plan: SplitPlan, least_nanos: int | None) -> str | None:
    """Why `remaining` cannot fund the plan's sub-tasks, or None when each share can pay for the
    first request of the route, `least_nanos`, and is more than nothing."""
    share = share_of(remaining, plan)
    if share <= 0:
        return f"the task has {format_usd(remaining)} left, too little to share among its sub-tasks"
    if least_nanos is not None and to_nanos(share) < least_nanos:
        return (
            f"the task has {format_usd(remaining)} left, so each of {len(plan.tasks)} sub-tasks "
            f"would get {format_usd(share)}, under the {format_usd(from_nanos(least_nanos))} "
            "one request reserves"
        )
    return None


def split_problems(
    parent: Task,
    plan: SplitPlan,
    approved: AcceptanceManifest,
    taken: Collection[str],
    taken_checks: Collection[str] = (),
    owner_approves: bool = False,
) -> list[str]:
    """Why a plan may not run as it stands. Empty means it stays inside the parent's paths,
    every approved check of the parent sits on the final sub-task, and the checks it adds are
    extra gates only. `taken` holds the task ids the run already uses and `taken_checks` the
    ids of checks other plans added. With `owner_approves`, a path outside the parent's and a
    decision the plan raises are not problems: they are what the owner is asked about."""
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
    proof = parent.kind is TaskKind.LEAN_PROOF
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
        if task is not join and task.added_check is None and task.lemma is None:
            problems.append(f"sub-task {task.id} has no check of its own")
        if task.lemma is not None and not proof:
            problems.append(f"sub-task {task.id} names a lemma, which belongs to a proof task")
        if proof and task.added_check is not None:
            problems.append(f"sub-task {task.id} adds a command check to a proof task")
        for pattern in task.writable_paths:
            if not owner_approves and not _inside(parent.writable_paths, pattern):
                problems.append(f"sub-task {task.id} may write {pattern}, outside the task's paths")
    for check in added:
        if check.id in approved_ids or check.id in seen or check.id in taken_checks:
            problems.append(f"the plan adds a check named {check.id}, which is already in use")
        seen.add(check.id)
        if check.adapter is not CheckAdapter.COMMAND or check.held_out or check.protected_paths:
            problems.append(f"the plan adds check {check.id}, which is not a plain command check")
        if check.environment != parent.environment:
            problems.append(f"the plan adds check {check.id} in another environment")
    if proof:
        problems += lean_problems(parent, plan, approved, taken_checks)
    for item in () if owner_approves else plan.proposed_decisions:
        if item.changes_scope or item.changes_theorem_meaning or item.changes_budget:
            problems.append(f"the plan proposes: {item.summary}")
    return problems


def _approved_of(parent: Task, approved: AcceptanceManifest) -> list[CheckDefinition]:
    known = {check.id for check in approved.checks}
    return [approved.check(each) for each in parent.acceptance_checks if each in known]


def lemma_derivations(
    plan: SplitPlan, parent_checks: Sequence[CheckDefinition]
) -> tuple[dict[str, DerivedLemma], list[str]]:
    """The checks each lemma step of `plan` gets from the approved Lean checks of its task, by
    step id, and what is wrong with the lemmas."""
    if all(sub.lemma is None for sub in plan.tasks):
        return {}, []
    base = inherited(parent_checks)
    if base is None:
        return {}, ["the task has no approved statement check for a lemma to follow"]
    found: dict[str, DerivedLemma] = {}
    problems: list[str] = []
    for sub in plan.tasks:
        if sub.lemma is None:
            continue
        reach = _reaches(plan, sub)
        earlier = [found[name] for name in found if name in reach]
        derived, issues = derive_lemma(plan.task_id(sub), sub.lemma, base, earlier)
        problems += issues
        if derived is not None:
            found[sub.id] = derived
    return found, problems


def lean_problems(
    parent: Task, plan: SplitPlan, approved: AcceptanceManifest, taken_checks: Collection[str]
) -> list[str]:
    """Why a plan may not split a proof task: the join must prove the approved theorem under the
    approved checks alone, and nothing but the join may write the file they judge or any file
    they pin. Each other step proves a lemma whose checks are derived from the approved ones."""
    checks = _approved_of(parent, approved)
    base = inherited(checks)
    if base is None:
        return [f"task {parent.id} has no approved statement check, so its proof cannot be split"]
    challenge = base.challenge
    proof_file = str(challenge.proof_file)
    pinned = {proof_file, str(challenge.target), *(item.path for item in challenge.upstream)}
    join = plan.join
    problems: list[str] = []
    if join.lemma is not None:
        problems.append(f"the final sub-task {join.id} proves a lemma, but it proves the theorem")
    if not may_write(join.writable_paths, proof_file):
        problems.append(f"the final sub-task {join.id} may not write the proof file {proof_file}")
    files = {sub.id: sub.lemma.proof_file for sub in plan.tasks if sub.lemma is not None}
    if len(set(files.values())) != len(files):
        problems.append("two sub-tasks prove their lemma in the same file")
    for sub in plan.tasks:
        for path in pinned - ({proof_file} if sub is join else set()):
            if any(glob_covers(pattern, path) for pattern in sub.writable_paths):
                problems.append(
                    f"sub-task {sub.id} may write {path}, which the approved checks pin"
                )
        for other, path in files.items():
            if other != sub.id and any(glob_covers(each, path) for each in sub.writable_paths):
                problems.append(f"sub-task {sub.id} may write the lemma file {path} of {other}")
        if sub.lemma is None:
            continue
        lemma = sub.lemma
        if lemma.proof_file in pinned or not may_write(sub.writable_paths, lemma.proof_file):
            problems.append(
                f"sub-task {sub.id} may not write its own lemma file {lemma.proof_file}"
            )
        if lemma.proof_file == proof_file or lemma.names(str(challenge.theorem)):
            problems.append(f"the lemma of sub-task {sub.id} names the approved theorem")
    derived, issues = lemma_derivations(plan, checks)
    problems += issues
    approved_ids = {check.id for check in approved.checks}
    for item in derived.values():
        for check in item.checks:
            if check.id in approved_ids or check.id in taken_checks or len(check.id) > MAX_ID_CHARS:
                problems.append(
                    f"the plan adds a check named {check.id}, which is too long or in use"
                )
    return problems


def check_ids_of(plan: SplitPlan, sub: SubTask) -> tuple[str, ...]:
    """The ids of the checks the plan adds for `sub`: its command check, or its lemma's four."""
    if sub.added_check is not None:
        return (sub.added_check.id,)
    if sub.lemma is not None:
        return tuple(f"{plan.task_id(sub)}-{suffix}" for suffix in PROOF_SUFFIXES)
    return ()


JOIN_NOTE = (
    "The approved checks build this file and the files its statement imports, so it cannot import "
    "the lemma files: copy the lemmas it needs into it, each with its proof, below what the file "
    "already declares and above the theorem."
)


def _goal_of(parent: Task, plan: SplitPlan, sub: SubTask) -> str:
    if parent.kind is TaskKind.LEAN_PROOF and sub is plan.join:
        return f"{sub.goal}\n\n{JOIN_NOTE}"
    if sub.lemma is None:
        return sub.goal
    return (
        f"{sub.goal}\n\nWrite {sub.lemma.proof_file} as the file below with each sorry replaced "
        f"by a proof. Keep every declaration it gives as it is.\n\n{sub.lemma.statement}"
    )


def sub_tasks(parent: Task, plan: SplitPlan) -> tuple[Task, ...]:
    """The tasks a plan stands for. Each takes an equal part of the budget the plan was accepted
    with, so together they cost no more than the parent had left, and the plan's first steps wait
    for what the parent waited for."""
    if plan.budget_usd is None:
        raise ValueError("a plan has no budget until it is accepted")
    share = share_of(plan.budget_usd, plan)
    names = {sub.id: plan.task_id(sub) for sub in plan.tasks}
    return tuple(
        Task(
            id=plan.task_id(sub),
            kind=parent.kind,
            change_type=parent.change_type,
            depends_on=tuple(names[name] for name in sub.depends_on) or parent.depends_on,
            environment=parent.environment,
            goal=_goal_of(parent, plan, sub),
            refactor=parent.refactor,
            writable_paths=sub.writable_paths,
            model_budget_usd=share,
            route_policy=parent.route_policy,
            trusted_target=sub.lemma.target if sub.lemma else parent.trusted_target,
            acceptance_checks=(*sub.approved_checks, *check_ids_of(plan, sub)),
        )
        for sub in plan.tasks
    )


def added_checks(
    plan: SplitPlan, parent_checks: Sequence[CheckDefinition] = ()
) -> dict[str, CheckDefinition]:
    """The checks an accepted plan adds. A lemma's are derived from `parent_checks`, the approved
    checks of the task the plan splits."""
    found = {task.added_check.id: task.added_check for task in plan.tasks if task.added_check}
    derived, problems = lemma_derivations(plan, parent_checks)
    if problems:
        raise ValueError("; ".join(problems))
    for item in derived.values():
        found |= {check.id: check for check in item.checks}
    return found

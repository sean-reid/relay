"""The run manifest a handoff submits, `run.yaml` in the bundle."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from relay_domain.base import Contract, known_version
from relay_domain.conventional import ChangeType, description_problem, title_problem
from relay_domain.graphs import find_cycle
from relay_domain.identifiers import (
    BranchName,
    CommitId,
    RelativeGlob,
    RelativePath,
    Repository,
    Slug,
    VersionedRef,
    glob_covers,
)
from relay_domain.milestones import MAX_MILESTONES, Milestone, milestone_problem
from relay_domain.money import Usd
from relay_domain.worksource import Closes, WorkSource

PLATFORM_WORKER_CEILING = 6
PROJECT_PROFILE = "personal-standard@1"
MAX_CARRY = 200
BREAKER_TASK = "breaker"


def _pull_title(value: str) -> str:
    if problem := title_problem(value):
        raise ValueError(f"pull_title {problem}")
    return value


def _pull_description(value: str) -> str:
    if problem := description_problem(value):
        raise ValueError(f"pull_description {problem}")
    return value


PullTitle = Annotated[str, AfterValidator(_pull_title)]
PullDescription = Annotated[str, AfterValidator(_pull_description)]


class TaskKind(StrEnum):
    CODE = "code"
    LEAN_PROOF = "lean_proof"
    DOCUMENTATION = "documentation"


class Autonomy(StrEnum):
    ROUTINE_CHOICES = "routine_choices"


class Publication(StrEnum):
    AUTO_MERGE_AFTER_CHECKS = "auto_merge_after_checks"
    PULL_REQUEST_ONLY = "pull_request_only"
    ON_REQUEST = "on_request"


def publishes_automatically(publication: Publication) -> bool:
    """Whether a run's result is published without the owner asking.

    Automatic means relay pushes the branch and opens the pull request when the run's checks
    pass; on request means the owner asks first. Relay never merges into the target branch
    under any value.
    """
    return publication is not Publication.ON_REQUEST


class Source(Contract):
    repository: Repository
    commit: CommitId
    target_branch: BranchName
    source_bundle: RelativePath | None = None


class Policy(Contract):
    project_profile: VersionedRef
    autonomy: Autonomy
    publication: Publication
    scope_changes: Literal["ask_owner"]
    theorem_meaning_changes: Literal["ask_owner"]
    sandbox_deployment_profile: VersionedRef | None = None


class Budget(Contract):
    total_usd: Usd
    model_usd: Usd
    compute_usd: Usd
    other_usd: Usd
    verification_model_reserve_usd: Usd
    escalation_model_usd: Usd | None = None
    breaker_model_usd: Usd | None = Field(
        default=None,
        description=(
            "What the step that tries to break the accepted result may spend. Unset, no such "
            "step runs. It is held beside the model budget and counted in the gross ceiling."
        ),
    )

    @model_serializer(mode="wrap")
    def _omit_no_pool(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A budget without an escalation pool or a breaker serializes as before those fields
        existed."""
        data: dict[str, Any] = handler(self)
        for name in ("escalation_model_usd", "breaker_model_usd"):
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @property
    def gross_ceiling_usd(self) -> Decimal:
        """The most the run can cost: its total plus the escalation pool and the breaker's
        budget, which the total does not hold."""
        return self.total_usd + (self.escalation_model_usd or 0) + (self.breaker_model_usd or 0)

    @model_validator(mode="after")
    def _parts_fit(self) -> Self:
        if self.model_usd + self.compute_usd + self.other_usd > self.total_usd:
            raise ValueError("model, compute, and other budgets exceed the run total")
        if self.verification_model_reserve_usd > self.model_usd:
            raise ValueError("the verification reserve exceeds the model budget it is part of")
        return self


class Escalation(Contract):
    """A dearer route policy a task moves to once its own attempts are used up."""

    to: VersionedRef
    task_budget_usd: Usd = Decimal("12.00")
    max_attempts: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def _budget_is_positive(self) -> Self:
        if self.task_budget_usd <= 0:
            raise ValueError("an escalated task needs a positive budget")
        return self


class Execution(Contract):
    max_parallel_tasks: int = Field(ge=1, le=PLATFORM_WORKER_CEILING)
    deadline_hours: int = Field(default=168, ge=1, le=720)
    max_attempt_hours: int = Field(default=2, ge=1, le=24)
    max_infrastructure_retries: int = Field(default=2, ge=0, le=10)
    max_semantic_attempts_per_task: int = Field(default=3, ge=1, le=10)
    escalation: Escalation | None = None
    answer_default_hours: int | None = Field(
        default=None,
        ge=1,
        le=720,
        description=(
            "Hours a question waits for the owner before the controller answers it with the "
            "question's own default, where it has one. Unset, no question takes a default."
        ),
    )

    @model_serializer(mode="wrap")
    def _omit_no_escalation(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Execution without escalation or an answer default serializes as before those fields
        existed."""
        data: dict[str, Any] = handler(self)
        for name in ("escalation", "answer_default_hours"):
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def _attempt_fits_deadline(self) -> Self:
        if self.max_attempt_hours > self.deadline_hours:
            raise ValueError("one attempt may not outlast the run deadline")
        return self


class Task(Contract):
    id: Slug
    kind: TaskKind
    change_type: ChangeType = ChangeType.FEAT
    depends_on: tuple[Slug, ...] = ()
    environment: VersionedRef
    goal: str = Field(min_length=1)
    writable_paths: tuple[RelativeGlob, ...] = Field(min_length=1)
    model_budget_usd: Usd
    route_policy: VersionedRef
    trusted_target: RelativePath | None = None
    acceptance_checks: tuple[Slug, ...] = Field(min_length=1)
    refactor: bool = Field(
        default=False,
        description=(
            "The task must not change behavior: prove grades it by regression guards that "
            "pass now, with no check that fails now beside them."
        ),
    )
    may_split: bool = Field(
        default=False,
        description=(
            "When the task is too big for one attempt, the controller may split it into "
            "planned sub-tasks inside its paths and budget instead of failing it."
        ),
    )
    change: bool = Field(
        default=False,
        description=(
            "A small change judged by regression guards, a snapshot check that fails now, and a "
            "review of the diff by a model in a fresh context, which must approve it."
        ),
    )

    @model_serializer(mode="wrap")
    def _omit_what_is_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A task that is not a refactor, may not split and is not a change serializes as it did
        before those flags existed, so the hash of every earlier manifest holds."""
        data: dict[str, Any] = handler(self)
        for name in ("refactor", "may_split", "change"):
            if not data.get(name):
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.refactor and self.kind is not TaskKind.CODE:
            raise ValueError(f"task {self.id} is a refactor but is not a code task")
        if self.change and self.kind is not TaskKind.CODE:
            raise ValueError(f"task {self.id} is a change but is not a code task")
        if self.change and self.may_split:
            raise ValueError(f"task {self.id} is a change and may split")
        if self.change and self.refactor:
            raise ValueError(f"task {self.id} is both a refactor and a change")
        if self.may_split and self.kind not in (TaskKind.CODE, TaskKind.LEAN_PROOF):
            raise ValueError(f"task {self.id} may split but is not a code or proof task")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"task {self.id} lists a dependency twice")
        if self.id in self.depends_on:
            raise ValueError(f"task {self.id} depends on itself")
        if len(set(self.acceptance_checks)) != len(self.acceptance_checks):
            raise ValueError(f"task {self.id} lists an acceptance check twice")
        if self.kind is TaskKind.LEAN_PROOF and self.trusted_target is None:
            raise ValueError(f"proof task {self.id} has no trusted target")
        if self.kind is not TaskKind.LEAN_PROOF and self.trusted_target is not None:
            raise ValueError(f"task {self.id} is not a proof task but names a trusted target")
        return self


class Acceptance(Contract):
    checks_manifest: RelativePath
    require_all_tasks: bool
    require_integrated_candidate_checks: bool
    require_complete_audit: bool


class RunManifest(Contract):
    schema_version: Literal["1.0", "1.1", "1.2", "1.3", "1.4", "1.5"]
    project_id: Slug
    source: Source
    brief: RelativePath
    context: RelativePath
    policy: Policy
    budget: Budget
    execution: Execution
    tasks: tuple[Task, ...] = Field(min_length=1)
    milestones: tuple[Milestone, ...] = Field(default=(), max_length=MAX_MILESTONES)
    pull_title: PullTitle | None = None
    pull_description: PullDescription | None = None
    work_source: WorkSource | None = None
    closes: Closes = ()
    carry: dict[Slug, Slug] = Field(default_factory=dict, max_length=MAX_CARRY)
    acceptance: Acceptance

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return known_version(value, ("1.0", "1.1", "1.2", "1.3", "1.4", "1.5"))

    @model_serializer(mode="wrap")
    def _omit_what_is_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A manifest without these fields serializes as it did when they did not exist, so the
        hash of every earlier manifest holds."""
        data: dict[str, Any] = handler(self)
        for name in ("milestones", "carry", "closes"):
            if not data.get(name):
                data.pop(name, None)
        for name in ("pull_title", "pull_description", "work_source"):
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names_source = self.work_source is not None or bool(self.closes)
        waits = self.execution.answer_default_hours is not None
        breaks = self.budget.breaker_model_usd is not None
        changes = any(task.change for task in self.tasks)
        if breaks != (self.schema_version == "1.4" or (breaks and self.schema_version == "1.5")):
            raise ValueError("a breaker budget is schema_version 1.4 or 1.5, and no other")
        if changes != (self.schema_version == "1.5"):
            raise ValueError("a change task is schema_version 1.5, and 1.5 is for it only")
        if waits and self.schema_version not in ("1.3", "1.4", "1.5"):
            raise ValueError("an answer default is schema_version 1.3, 1.4 or 1.5")
        if self.schema_version == "1.3" and not waits:
            raise ValueError("an answer default is schema_version 1.3, and 1.3 is for it only")
        if names_source and self.schema_version not in ("1.2", "1.3", "1.4", "1.5"):
            raise ValueError("a source or closed issues need schema_version 1.2")
        if breaks and any(task.id == BREAKER_TASK for task in self.tasks):
            raise ValueError(f"a run with a breaker budget has no task named {BREAKER_TASK}")
        if self.schema_version == "1.2" and not names_source:
            raise ValueError("schema_version 1.2 is for a manifest with a source or closed issues")
        if self.schema_version == "1.0" and any(task.refactor for task in self.tasks):
            raise ValueError("a refactor task needs schema_version 1.1")
        if self.schema_version == "1.0" and any(task.may_split for task in self.tasks):
            raise ValueError("a task that may split needs schema_version 1.1")
        ids = [task.id for task in self.tasks]
        duplicates = sorted({task_id for task_id in ids if ids.count(task_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate task ids: {', '.join(duplicates)}")
        known = set(ids)
        for task in self.tasks:
            missing = sorted(set(task.depends_on) - known)
            if missing:
                raise ValueError(f"task {task.id} depends on unknown tasks: {', '.join(missing)}")
        cycle = find_cycle({task.id: task.depends_on for task in self.tasks})
        if cycle:
            raise ValueError(f"task dependencies form a cycle: {' -> '.join(cycle)}")
        problem = milestone_problem(
            self.milestones, {task.id: task.depends_on for task in self.tasks}
        )
        if problem:
            raise ValueError(problem)
        unknown = sorted(set(self.carry) - known)
        if unknown:
            raise ValueError(f"carry names unknown tasks: {', '.join(unknown)}")
        if len(set(self.carry.values())) != len(self.carry):
            raise ValueError("carry takes one earlier task over into two")

        allocated = sum((task.model_budget_usd for task in self.tasks), Decimal(0))
        if allocated + self.budget.verification_model_reserve_usd > self.budget.model_usd:
            raise ValueError(
                "task model budgets plus the verification reserve exceed the run model budget"
            )

        self._pool_fits()

        for target in sorted({task.trusted_target for task in self.tasks if task.trusted_target}):
            for task in self.tasks:
                for pattern in task.writable_paths:
                    if glob_covers(pattern, target):
                        raise ValueError(
                            f"task {task.id} may write {pattern}, which covers the trusted target {target}"
                        )
        return self

    def _pool_fits(self) -> None:
        escalation, pool = self.execution.escalation, self.budget.escalation_model_usd
        if escalation is None:
            if pool is not None:
                raise ValueError(
                    "budget.escalation_model_usd is set but execution.escalation is not"
                )
            return
        if pool is None or pool <= 0:
            raise ValueError("execution.escalation needs a positive budget.escalation_model_usd")
        if pool < escalation.task_budget_usd:
            raise ValueError("the escalation pool is smaller than the budget of one escalated task")

    def task(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(task_id)

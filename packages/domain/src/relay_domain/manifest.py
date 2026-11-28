"""The run manifest a handoff submits, `run.yaml` in the bundle."""

from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.conventional import ChangeType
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
from relay_domain.money import Usd

PLATFORM_WORKER_CEILING = 6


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

    @model_validator(mode="after")
    def _parts_fit(self) -> Self:
        if self.model_usd + self.compute_usd + self.other_usd > self.total_usd:
            raise ValueError("model, compute, and other budgets exceed the run total")
        if self.verification_model_reserve_usd > self.model_usd:
            raise ValueError("the verification reserve exceeds the model budget it is part of")
        return self


class Execution(Contract):
    max_parallel_tasks: int = Field(ge=1, le=PLATFORM_WORKER_CEILING)
    deadline_hours: int = Field(default=168, ge=1, le=720)
    max_attempt_hours: int = Field(default=2, ge=1, le=24)
    max_infrastructure_retries: int = Field(default=2, ge=0, le=10)
    max_semantic_attempts_per_task: int = Field(default=3, ge=1, le=10)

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

    @model_validator(mode="after")
    def _shape(self) -> Self:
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
    schema_version: Literal["1.0"]
    project_id: Slug
    source: Source
    brief: RelativePath
    context: RelativePath
    policy: Policy
    budget: Budget
    execution: Execution
    tasks: tuple[Task, ...] = Field(min_length=1)
    acceptance: Acceptance

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        ids = [task.id for task in self.tasks]
        duplicates = sorted({task_id for task_id in ids if ids.count(task_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate task ids: {', '.join(duplicates)}")
        known = set(ids)
        for task in self.tasks:
            missing = sorted(set(task.depends_on) - known)
            if missing:
                raise ValueError(f"task {task.id} depends on unknown tasks: {', '.join(missing)}")
        cycle = _find_cycle({task.id: task.depends_on for task in self.tasks})
        if cycle:
            raise ValueError(f"task dependencies form a cycle: {' -> '.join(cycle)}")

        allocated = sum((task.model_budget_usd for task in self.tasks), Decimal(0))
        if allocated + self.budget.verification_model_reserve_usd > self.budget.model_usd:
            raise ValueError(
                "task model budgets plus the verification reserve exceed the run model budget"
            )

        for target in sorted({task.trusted_target for task in self.tasks if task.trusted_target}):
            for task in self.tasks:
                for pattern in task.writable_paths:
                    if glob_covers(pattern, target):
                        raise ValueError(
                            f"task {task.id} may write {pattern}, which covers the trusted target {target}"
                        )
        return self

    def task(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(task_id)


def _find_cycle(graph: dict[str, tuple[str, ...]]) -> list[str]:
    done: set[str] = set()
    for start in graph:
        if start in done:
            continue
        trail: list[str] = []
        on_trail: set[str] = set()
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack.pop()
            if index == 0:
                trail.append(node)
                on_trail.add(node)
            deps = graph[node]
            if index < len(deps):
                stack.append((node, index + 1))
                nxt = deps[index]
                if nxt in on_trail:
                    return [*trail[trail.index(nxt) :], nxt]
                if nxt not in done:
                    stack.append((nxt, 0))
            else:
                done.add(node)
                on_trail.discard(node)
                trail.pop()
    return []

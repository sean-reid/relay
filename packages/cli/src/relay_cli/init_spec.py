"""The spec `agentctl init` reads: the judgment of a handoff, and nothing it can derive."""

import re
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.environments import LEAN, SHELL
from relay_domain.identifiers import BranchName, RelativeGlob, RelativePath, Slug
from relay_domain.loading import explain, load_yaml
from relay_domain.manifest import Publication, TaskKind
from relay_domain.money import Usd
from relay_domain.routes import GROUNDED_WRITING, SMALL_CODE, STANDARD_CODE, TOP_CODE

DERIVED = frozenset({"lean_build", "lean_axioms", "lean_challenge", "lean_recheck"})
PROOF_SUFFIXES = ("builds", "statement", "axioms", "kernel")
BUILD_SECONDS = 600
CHECK_SECONDS = 900


class Tier(StrEnum):
    SMALL = "small"
    STANDARD = "standard"
    TOP = "top"


TIER_BUDGETS = {
    Tier.SMALL: Decimal("1.00"),
    Tier.STANDARD: Decimal("3.00"),
    Tier.TOP: Decimal("12.00"),
}
CODE_ROUTES = {Tier.SMALL: SMALL_CODE, Tier.STANDARD: STANDARD_CODE, Tier.TOP: TOP_CODE}


def route_policy(kind: TaskKind, tier: Tier) -> str:
    return GROUNDED_WRITING if kind is TaskKind.DOCUMENTATION else CODE_ROUTES[tier]


def environment(kind: TaskKind) -> str:
    return LEAN if kind is TaskKind.LEAN_PROOF else SHELL


class CheckSpec(Contract):
    id: Slug
    kind: str = "command"
    argv: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: int = Field(ge=1, le=6 * 3600)
    protected_paths: tuple[RelativeGlob, ...] | None = None
    held_out: RelativePath | None = None
    feedback_pattern: str | None = Field(default=None, min_length=1, max_length=500)
    regression_guard: bool = False

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if self.kind in DERIVED:
            raise ValueError(
                f"check {self.id}: Lean checks are derived from a lean_proof task, not listed"
            )
        if self.kind != "command":
            raise ValueError(f"check {self.id}: unknown check kind {self.kind}")
        if self.feedback_pattern is not None and self.held_out is None:
            raise ValueError(f"check {self.id}: a feedback pattern needs held-out files")
        if self.feedback_pattern is not None:
            try:
                re.compile(self.feedback_pattern)
            except re.error as error:
                raise ValueError(
                    f"check {self.id}: the feedback pattern does not compile: {error}"
                ) from error
        return self


class TaskSpec(Contract):
    id: Slug
    kind: TaskKind
    goal: str | None = Field(default=None, min_length=1)
    writable_paths: tuple[RelativeGlob, ...] = ()
    checks: tuple[Slug, ...] = ()
    proof_file: RelativePath | None = None
    theorem: str | None = Field(default=None, pattern=r"^\S+$")
    build_timeout_seconds: int = Field(default=BUILD_SECONDS, ge=1, le=6 * 3600)
    check_timeout_seconds: int = Field(default=CHECK_SECONDS, ge=1, le=6 * 3600)
    tier: Tier = Tier.SMALL
    budget_usd: Usd | None = None
    depends_on: tuple[Slug, ...] = ()
    context: tuple[RelativePath, ...] = ()

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if self.kind is not TaskKind.LEAN_PROOF:
            if self.proof_file is not None or self.theorem is not None:
                raise ValueError(
                    f"task {self.id}: proof_file and theorem belong to lean_proof tasks"
                )
            if not self.goal or not self.writable_paths or not self.checks:
                raise ValueError(f"task {self.id}: needs a goal, writable_paths and checks")
            return self
        if self.proof_file is None or self.theorem is None:
            raise ValueError(f"task {self.id}: a lean_proof task needs proof_file and theorem")
        if len(self.id) > 63 - max(len(name) for name in PROOF_SUFFIXES) - 1:
            raise ValueError(f"task {self.id}: the id is too long to name its Lean checks")
        return self

    @property
    def goal_text(self) -> str:
        if self.goal:
            return self.goal
        return f"Replace the sorry in {self.proof_file} with a proof of {self.theorem}, leaving the statement as given."

    @property
    def writable(self) -> tuple[str, ...]:
        if self.writable_paths or self.proof_file is None:
            return self.writable_paths
        return (self.proof_file,)

    @property
    def check_ids(self) -> tuple[str, ...]:
        derived = tuple(f"{self.id}-{name}" for name in PROOF_SUFFIXES) if self.proof_file else ()
        return self.checks + derived

    @property
    def budget(self) -> Decimal:
        return TIER_BUDGETS[self.tier] if self.budget_usd is None else self.budget_usd


class HandoffSpec(Contract):
    schema_version: Literal["1.0"] = "1.0"
    project_id: Slug | None = None
    target_branch: BranchName | None = None
    publication: Publication = Publication.ON_REQUEST
    deadline_hours: int | None = Field(default=None, ge=1, le=720)
    brief: RelativePath
    tasks: tuple[TaskSpec, ...] = Field(min_length=1)
    checks: tuple[CheckSpec, ...] = ()

    @model_validator(mode="after")
    def _references(self) -> Self:
        if problems := _spec_problems(self):
            raise ValueError("; ".join(problems))
        return self


def read_spec(path: Path) -> tuple[HandoffSpec | None, list[str]]:
    """Parse a spec file, returning it or every reason it cannot be used."""
    try:
        data: Any = load_yaml(path.read_text(encoding="utf-8"))
        return HandoffSpec.model_validate(data), []
    except (OSError, ValueError, yaml.YAMLError) as error:
        return None, [f"{path.name}: {explain(error)}"]


def _duplicates(names: list[str]) -> list[str]:
    return sorted({name for name in names if names.count(name) > 1})


def _spec_problems(spec: HandoffSpec) -> list[str]:
    problems = [f"duplicate task id {name}" for name in _duplicates([t.id for t in spec.tasks])]
    derived = [name for task in spec.tasks for name in task.check_ids[len(task.checks) :]]
    problems += [
        f"duplicate check id {name}" for name in _duplicates([c.id for c in spec.checks] + derived)
    ]
    tasks = {task.id for task in spec.tasks}
    checks = {check.id for check in spec.checks}
    for task in spec.tasks:
        problems += [
            f"task {task.id} depends on the unknown task {name}"
            for name in task.depends_on
            if name not in tasks
        ]
        problems += [
            f"task {task.id} names the undefined check {name}"
            for name in task.checks
            if name not in checks
        ]
    return problems

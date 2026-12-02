"""The spec `agentctl init` reads: the judgment of a handoff, and nothing it can derive."""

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

LATER = {
    "held_out": "held-out files",
    "lean_build": "Lean checks",
    "lean_axioms": "Lean checks",
    "lean_challenge": "Lean checks",
    "lean_recheck": "Lean checks",
}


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
    protected_paths: tuple[RelativeGlob, ...] = ()
    held_out: str | None = None

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if self.held_out is not None:
            raise ValueError(f"check {self.id}: agentctl init cannot write held-out files yet")
        if self.kind != "command":
            what = LATER.get(self.kind)
            if what:
                raise ValueError(f"check {self.id}: agentctl init cannot write {what} yet")
            raise ValueError(f"check {self.id}: unknown check kind {self.kind}")
        return self


class TaskSpec(Contract):
    id: Slug
    kind: TaskKind
    goal: str = Field(min_length=1)
    writable_paths: tuple[RelativeGlob, ...] = Field(min_length=1)
    checks: tuple[Slug, ...] = Field(min_length=1)
    tier: Tier = Tier.SMALL
    budget_usd: Usd | None = None
    depends_on: tuple[Slug, ...] = ()
    context: tuple[RelativePath, ...] = ()

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if self.kind is TaskKind.LEAN_PROOF:
            raise ValueError(
                f"task {self.id}: agentctl init cannot write proof tasks yet, "
                "they need held-out files and Lean checks"
            )
        return self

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
    checks: tuple[CheckSpec, ...] = Field(min_length=1)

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
    problems += [f"duplicate check id {name}" for name in _duplicates([c.id for c in spec.checks])]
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

"""The spec `agentctl init` reads: the judgment of a handoff, and nothing it can derive."""

import re
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import Field, field_validator, model_validator

from relay_domain.base import Contract
from relay_domain.environments import GENERIC, GO, LEAN, NODE, RUST, SHELL
from relay_domain.identifiers import BranchName, RelativeGlob, RelativePath, Slug, may_write
from relay_domain.loading import explain, load_yaml
from relay_domain.manifest import Publication, TaskKind
from relay_domain.milestones import MAX_MILESTONES, MAX_TITLE, Milestone, milestone_problem
from relay_domain.money import Usd
from relay_domain.routes import (
    GROUNDED_WRITING,
    SMALL_CODE,
    STANDARD_CODE,
    TOP_CODE,
    can_escalate,
)

DERIVED = frozenset({"lean_build", "lean_axioms", "lean_challenge", "lean_recheck"})
PROOF_SUFFIXES = ("builds", "statement", "axioms", "kernel")
DOCUMENT_SUFFIXES = ("sections", "words", "links", "claims", "build")
DOCUMENT_SUFFIXES_LONGEST = max(len(name) for name in DOCUMENT_SUFFIXES)
MARKDOWN = (".md", ".markdown")
BUILD_SECONDS = 600
CHECK_SECONDS = 900
VERIFY_SECONDS = 1500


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
ESCALATION_MAX_ATTEMPTS = 2


def route_policy(kind: TaskKind, tier: Tier) -> str:
    return GROUNDED_WRITING if kind is TaskKind.DOCUMENTATION else CODE_ROUTES[tier]


def environment(kind: TaskKind) -> str:
    return LEAN if kind is TaskKind.LEAN_PROOF else SHELL


LANGUAGE_ENVIRONMENTS = {"go": GO, "rust": RUST, "typescript": NODE}


def task_environment(task: "TaskSpec") -> str:
    if task.language is not None:
        return LANGUAGE_ENVIRONMENTS[task.language]
    return GENERIC if task.document is not None else environment(task.kind)


def check_environment(spec: "HandoffSpec", check_id: str) -> str:
    """The environment a listed check runs in: its tasks' language, else the shell one."""
    for task in spec.tasks:
        if task.language is not None and check_id in task.checks:
            return LANGUAGE_ENVIRONMENTS[task.language]
    return SHELL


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


class DocumentSpec(Contract):
    """A Markdown document a task writes, and what its derived checks hold it to."""

    path: RelativePath
    sections: tuple[str, ...] = Field(min_length=1, max_length=50)
    ordered: bool = True
    min_words: int | None = Field(default=None, ge=1)
    max_words: int | None = Field(default=None, ge=1)
    claims: RelativePath | None = None
    claims_given: bool = False
    min_claims: int = Field(default=1, ge=1)
    sources: tuple[RelativePath, ...] = ()

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if not self.path.endswith(MARKDOWN):
            raise ValueError(f"the document {self.path} is not a Markdown file (.md)")
        for title in self.sections:
            if not title.strip():
                raise ValueError("a section title is empty")
            if title != title.strip():
                raise ValueError(f"the section title {title!r} has leading or trailing whitespace")
            if not title.isprintable():
                raise ValueError(f"the section title {title!r} has a control character")
        for name in (self.path, self.claims or ""):
            if name.startswith("-"):
                raise ValueError(
                    f"the path {name} begins with '-', which relay-doc reads as a flag"
                )
        low, high = self.min_words, self.max_words
        if low is not None and high is not None and low > high:
            raise ValueError("min_words is over max_words")
        if self.claims is None:
            if self.claims_given or self.sources or self.min_claims != 1:
                raise ValueError("claims_given, sources and min_claims need a claims map path")
        else:
            if not self.sources:
                raise ValueError("a claims map needs sources: the files its quotes may come from")
            if self.claims == self.path:
                raise ValueError("the claims map and the document are the same file")
            for source in self.sources:
                for what, name in (("document", self.path), ("claims map", self.claims)):
                    mapped = what == "document" or not self.claims_given
                    if mapped and (name == source or name.startswith(f"{source}/")):
                        raise ValueError(
                            f"the {what} {name} lies under the source {source}, "
                            "which the checks protect, so the task could never write it"
                        )
        return self

    @property
    def check_names(self) -> tuple[str, ...]:
        names = ["sections"]
        if self.min_words is not None or self.max_words is not None:
            names.append("words")
        names.append("links")
        if self.claims is not None:
            names.append("claims")
        return (*names, "build")

    @property
    def written(self) -> tuple[str, ...]:
        mapped = self.claims is not None and not self.claims_given
        return (self.path, *((self.claims,) if mapped and self.claims else ()))


class TaskSpec(Contract):
    id: Slug
    kind: TaskKind
    goal: str | None = Field(default=None, min_length=1)
    writable_paths: tuple[RelativeGlob, ...] = ()
    checks: tuple[Slug, ...] = ()
    proof_file: RelativePath | None = None
    theorem: str | None = Field(default=None, pattern=r"^\S+$")
    build_timeout_seconds: int = Field(default=BUILD_SECONDS, ge=1, le=6 * 3600)
    check_timeout_seconds: int | None = Field(default=None, ge=1, le=6 * 3600)
    tier: Tier = Tier.SMALL
    budget_usd: Usd | None = None
    depends_on: tuple[Slug, ...] = ()
    context: tuple[RelativePath, ...] = ()
    document: DocumentSpec | None = None
    language: Literal["go", "rust", "typescript"] | None = None

    @property
    def check_seconds(self) -> int:
        if self.check_timeout_seconds is not None:
            return self.check_timeout_seconds
        return VERIFY_SECONDS if self.kind is TaskKind.LEAN_PROOF else CHECK_SECONDS

    @model_validator(mode="after")
    def _supported(self) -> Self:
        if self.language is not None and (self.kind is not TaskKind.CODE or self.document):
            raise ValueError(f"task {self.id}: language {self.language} belongs to a code task")
        if self.document is not None:
            return self._document_task(self.document)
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

    def _document_task(self, document: DocumentSpec) -> Self:
        if self.kind is not TaskKind.DOCUMENTATION:
            raise ValueError(f"task {self.id}: a document belongs to a documentation task")
        if self.proof_file is not None or self.theorem is not None:
            raise ValueError(f"task {self.id}: a document task has no proof_file or theorem")
        if not self.goal:
            raise ValueError(f"task {self.id}: needs a goal")
        if len(self.id) > 63 - DOCUMENT_SUFFIXES_LONGEST - 1:
            raise ValueError(f"task {self.id}: the id is too long to name its document checks")
        for path in document.written:
            if self.writable_paths and not may_write(self.writable_paths, path):
                raise ValueError(f"task {self.id}: writable_paths do not cover {path}")
        return self

    @property
    def goal_text(self) -> str:
        if self.goal:
            return self.goal
        return f"Replace the sorry in {self.proof_file} with a proof of {self.theorem}, leaving the statement as given."

    @property
    def writable(self) -> tuple[str, ...]:
        if self.writable_paths:
            return self.writable_paths
        if self.document is not None:
            return self.document.written
        return (self.proof_file,) if self.proof_file is not None else ()

    @property
    def check_ids(self) -> tuple[str, ...]:
        names: tuple[str, ...] = PROOF_SUFFIXES if self.proof_file else ()
        names += self.document.check_names if self.document else ()
        return self.checks + tuple(f"{self.id}-{name}" for name in names)

    @property
    def budget(self) -> Decimal:
        return TIER_BUDGETS[self.tier] if self.budget_usd is None else self.budget_usd


class MilestoneSpec(Contract):
    """A group of tasks that becomes one pull request. Listed in the order they land."""

    id: Slug
    title: str = Field(min_length=1, max_length=MAX_TITLE, pattern=r"^[^\r\n]+$")
    tasks: tuple[Slug, ...] = ()
    depends_on: tuple[Slug, ...] = ()


class HandoffSpec(Contract):
    schema_version: Literal["1.0"] = "1.0"
    project_id: Slug | None = None
    target_branch: BranchName | None = None
    publication: Publication = Publication.ON_REQUEST
    deadline_hours: int | None = Field(default=None, ge=1, le=720)
    brief: RelativePath
    tasks: tuple[TaskSpec, ...] = Field(min_length=1)
    checks: tuple[CheckSpec, ...] = ()
    milestones: tuple[MilestoneSpec, ...] = Field(default=(), max_length=MAX_MILESTONES)
    escalate_to: Tier | None = None
    escalation_task_budget_usd: Usd | None = None
    escalation_max_attempts: int | None = Field(default=None, ge=1, le=5)
    escalation_pool_usd: Usd | None = None

    @field_validator("escalate_to", mode="before")
    @classmethod
    def _known_tier(cls, value: Any) -> Any:
        if value is not None and not (isinstance(value, str) and value in list(Tier)):
            names = ", ".join(tier.value for tier in Tier)
            raise ValueError(f"escalate_to {value!r} is not a tier; the tiers are {names}")
        return value

    @property
    def escalating(self) -> tuple[TaskSpec, ...]:
        """The tasks that can move to the escalation tier, by the rule the controller applies."""
        if self.escalate_to is None:
            return ()
        target = CODE_ROUTES[self.escalate_to]
        return tuple(
            task for task in self.tasks if can_escalate(route_policy(task.kind, task.tier), target)
        )

    @property
    def escalation_budget(self) -> Decimal:
        """The stated budget of an escalated task, else the budget of a task on the target tier."""
        if self.escalation_task_budget_usd is not None:
            return self.escalation_task_budget_usd
        assert self.escalate_to is not None
        return TIER_BUDGETS[self.escalate_to]

    @property
    def escalation_pool(self) -> Decimal:
        if self.escalation_pool_usd is not None:
            return self.escalation_pool_usd
        return self.escalation_budget * len(self.escalating)

    @property
    def stacked(self) -> tuple[Milestone, ...]:
        """The milestones as the manifest carries them: each also depends on the milestones
        holding the tasks its own tasks depend on."""
        owner = {task: item.id for item in self.milestones for task in item.tasks}
        needs = {task.id: task.depends_on for task in self.tasks}
        stacked = []
        for item in self.milestones:
            held = {owner.get(name) for task in item.tasks for name in needs.get(task, ())}
            wanted = set(item.depends_on) | held
            wanted.discard(item.id)
            earlier = [other.id for other in self.milestones if other.id in wanted]
            stacked.append(
                Milestone(id=item.id, title=item.title, tasks=item.tasks, depends_on=tuple(earlier))
            )
        return tuple(stacked)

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
    problems += _escalation_problems(spec)
    tasks = {task.id for task in spec.tasks}
    checks = {check.id for check in spec.checks}
    for check in spec.checks:
        users = {task.language for task in spec.tasks if check.id in task.checks}
        if len(users) > 1:
            problems.append(f"check {check.id} is named by tasks of different languages")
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
    return problems + _milestone_problems(spec)


def _milestone_problems(spec: HandoffSpec) -> list[str]:
    if not spec.milestones:
        return []
    problems = [
        f"milestone {name} is listed twice"
        for name in _duplicates([item.id for item in spec.milestones])
    ]
    tasks = {task.id: task.depends_on for task in spec.tasks}
    rank = {item.id: index for index, item in enumerate(spec.milestones)}
    owner: dict[str, str] = {}
    for item in spec.milestones:
        if not item.tasks:
            problems.append(f"milestone {item.id} has no tasks")
        problems += [
            f"milestone {item.id} lists the task {name} twice"
            for name in _duplicates(list(item.tasks))
        ]
        for name in item.tasks:
            if name not in tasks:
                problems.append(f"milestone {item.id} names the unknown task {name}")
            elif name in owner and owner[name] != item.id:
                problems.append(f"task {name} is in milestones {owner[name]} and {item.id}")
            else:
                owner.setdefault(name, item.id)
        for name in item.depends_on:
            if name not in rank:
                problems.append(f"milestone {item.id} depends on the unknown milestone {name}")
            elif rank[name] >= rank[item.id]:
                problems.append(
                    f"milestone {item.id} depends on {name}, which is not listed before it"
                )
    problems += [
        f"task {name} is in no milestone, and every task needs one when milestones are listed"
        for name in tasks
        if name not in owner
    ]
    for name, home in owner.items():
        for need in tasks[name]:
            if need in owner and rank[owner[need]] > rank[home]:
                problems.append(
                    f"task {name} in milestone {home} depends on {need} in the later "
                    f"milestone {owner[need]}"
                )
    if problems or any(name not in tasks for needs in tasks.values() for name in needs):
        return problems
    left = milestone_problem(spec.stacked, tasks)
    return [left] if left else []


def _escalation_problems(spec: HandoffSpec) -> list[str]:
    stated = [
        name
        for name in (
            "escalation_task_budget_usd",
            "escalation_max_attempts",
            "escalation_pool_usd",
        )
        if getattr(spec, name) is not None
    ]
    if spec.escalate_to is None:
        return (
            [f"{', '.join(stated)} need escalate_to, the tier a task moves up to"] if stated else []
        )
    problems: list[str] = []
    if not spec.escalating:
        problems.append(
            f"escalate_to {spec.escalate_to.value} has nothing to escalate: only a code task "
            "on a cheaper tier does"
        )
    budget = spec.escalation_task_budget_usd
    if budget is not None and budget <= 0:
        problems.append("escalation_task_budget_usd is not positive")
    pool = spec.escalation_pool_usd
    if pool is not None and spec.escalation_budget > 0 and pool < spec.escalation_budget:
        problems.append(
            f"escalation_pool_usd {pool} is below one escalated task's budget "
            f"{spec.escalation_budget}"
        )
    return problems

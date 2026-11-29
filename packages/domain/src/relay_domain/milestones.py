"""Milestones: named groups of a manifest's tasks that each become one pull request.

Every read of a run's milestones goes through the functions here, which take the milestones as
a sequence, so a later replanning record can replace the manifest as the source.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.graphs import find_cycle
from relay_domain.identifiers import Slug

MAX_MILESTONES = 64
MAX_TITLE = 120


class Milestone(Contract):
    id: Slug
    title: str = Field(min_length=1, max_length=MAX_TITLE, pattern=r"^[^\r\n]+$")
    tasks: tuple[Slug, ...] = Field(min_length=1)
    depends_on: tuple[Slug, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if len(set(self.tasks)) != len(self.tasks):
            raise ValueError(f"milestone {self.id} lists a task twice")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"milestone {self.id} lists a dependency twice")
        if self.id in self.depends_on:
            raise ValueError(f"milestone {self.id} depends on itself")
        return self


def milestone_problem(
    milestones: Sequence[Milestone], task_dependencies: Mapping[str, tuple[str, ...]]
) -> str | None:
    """The first way the milestones do not fit the tasks, or None.

    `task_dependencies` maps each task id of the manifest to the ids it depends on.
    """
    if not milestones:
        return None
    ids = [milestone.id for milestone in milestones]
    duplicates = sorted({name for name in ids if ids.count(name) > 1})
    if duplicates:
        return f"duplicate milestone ids: {', '.join(duplicates)}"
    for milestone in milestones:
        missing = sorted(set(milestone.depends_on) - set(ids))
        if missing:
            return f"milestone {milestone.id} depends on unknown milestones: {', '.join(missing)}"
    cycle = find_cycle({milestone.id: milestone.depends_on for milestone in milestones})
    if cycle:
        return f"milestone dependencies form a cycle: {' -> '.join(cycle)}"

    owner: dict[str, str] = {}
    for milestone in milestones:
        unknown = sorted(set(milestone.tasks) - set(task_dependencies))
        if unknown:
            return f"milestone {milestone.id} names unknown tasks: {', '.join(unknown)}"
        for task_id in milestone.tasks:
            if task_id in owner:
                return f"task {task_id} is in milestones {owner[task_id]} and {milestone.id}"
            owner[task_id] = milestone.id
    unplaced = [task_id for task_id in task_dependencies if task_id not in owner]
    if unplaced:
        return f"tasks in no milestone: {', '.join(unplaced)}"

    reach = {milestone.id: _reachable(milestone.id, milestones) for milestone in milestones}
    for task_id, dependencies in task_dependencies.items():
        home = owner[task_id]
        for dependency in dependencies:
            if owner[dependency] not in reach[home]:
                return (
                    f"task {task_id} in milestone {home} depends on {dependency} in milestone "
                    f"{owner[dependency]}, which {home} does not depend on"
                )
    return None


def _reachable(start: str, milestones: Sequence[Milestone]) -> set[str]:
    """The milestone itself and every milestone it depends on, directly or not."""
    edges = {milestone.id: milestone.depends_on for milestone in milestones}
    found = {start}
    pending = [start]
    while pending:
        for name in edges[pending.pop()]:
            if name not in found:
                found.add(name)
                pending.append(name)
    return found


def milestone_of(milestones: Sequence[Milestone], task_id: str) -> Milestone | None:
    """The milestone holding the task, or None when there is none."""
    return next((milestone for milestone in milestones if task_id in milestone.tasks), None)


def in_dependency_order(milestones: Sequence[Milestone]) -> tuple[Milestone, ...]:
    """The milestones with each after the ones it depends on, otherwise in the order given."""
    placed: list[Milestone] = []
    done: set[str] = set()
    waiting = list(milestones)
    while waiting:
        ready = next(
            (milestone for milestone in waiting if set(milestone.depends_on) <= done), None
        )
        if ready is None:
            raise ValueError("milestone dependencies cannot be put in order")
        waiting.remove(ready)
        placed.append(ready)
        done.add(ready.id)
    return tuple(placed)


def workable(milestones: Sequence[Milestone], merged: Collection[str]) -> tuple[Milestone, ...]:
    """The milestones not yet merged whose dependencies all are, in the order given.

    Ids in `merged` that name no milestone are ignored.
    """
    return tuple(
        milestone
        for milestone in milestones
        if milestone.id not in merged and set(milestone.depends_on) <= set(merged)
    )

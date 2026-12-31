"""The escalation pool's arithmetic: what escalated tasks hold of it and whether another may escalate."""

from collections.abc import Iterable
from typing import NamedTuple

from relay_domain.states import TaskState

FINISHED = (TaskState.ACCEPTED, TaskState.FAILED, TaskState.CANCELLED)
NO_ESCALATION = (
    "the task is to run on the stronger model, but the handoff names none or sets no money aside"
)


class EscalatedTask(NamedTuple):
    """A task with an attempt above its own policy, or moved up and waiting to run there."""

    finished: bool
    spent_nanos: int | None


class PoolStanding(NamedTuple):
    """`committed_nanos` and `free_nanos` are None when a spend could not be read; `free_nanos`
    never goes below zero, and `over_committed` says when the commitments pass the pool."""

    committed_nanos: int | None
    free_nanos: int | None
    over_committed: bool
    can_escalate: bool


def pool_standing(
    pool_nanos: int, task_budget_nanos: int, tasks: Iterable[EscalatedTask]
) -> PoolStanding:
    """What the escalated tasks commit of the pool, and whether one more task budget still fits.

    A task that is not finished commits a whole task budget. A finished task commits the smaller
    of the task budget and what its attempts above their own policy spent, settled and held
    funds together (`spent_nanos`, summed by the caller). A finished task whose spend is None
    cannot be counted, so nothing is committed or free and no task may escalate.
    """
    committed = 0
    for task in tasks:
        if not task.finished:
            committed += task_budget_nanos
        elif task.spent_nanos is None:
            return PoolStanding(None, None, False, False)
        else:
            committed += min(task_budget_nanos, task.spent_nanos)
    return PoolStanding(
        committed,
        max(0, pool_nanos - committed),
        committed > pool_nanos,
        committed + task_budget_nanos <= pool_nanos,
    )

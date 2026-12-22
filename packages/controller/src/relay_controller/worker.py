"""What the controller hands a worker for one attempt, and what a worker is."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import Field

from relay_controller.deps_types import Installed
from relay_domain.base import Contract
from relay_domain.breaker import BreakerReport
from relay_domain.manifest import Task
from relay_domain.results import TaskResult
from relay_domain.review import ReviewVerdict
from relay_domain.splitting import SplitPlan


class Feedback(Contract):
    """One check an earlier attempt failed, with one line per failing id."""

    attempt: int = Field(ge=1)
    check_id: str = Field(min_length=1)
    lines: tuple[str, ...]


class Answered(Contract):
    """A question put to the owner and what the owner said."""

    question: str
    answer: str


@dataclass(frozen=True)
class Assignment:
    run_id: str
    task: Task
    attempt_id: str
    number: int
    route_policy: str
    rung: int
    base_commit: str
    tree: Path
    brief: str
    can_split: bool = False
    feedback: tuple[Feedback, ...] = ()
    notes: tuple[str, ...] = ()
    answers: tuple[Answered, ...] = ()
    hints: tuple[str, ...] = ()
    environment_note: str = ""
    showing: str = ""
    protected: tuple[str, ...] = ()
    dependencies: Mapping[str, Installed] = field(default_factory=dict)


HOST_STOPPED = "the host stopped before the attempt finished"


class AttemptHeldError(Exception):
    """A worker ended its attempt for a reason that is neither the task's nor a fault: the
    attempt is set aside and the task goes back to ready, with no count against it."""


@runtime_checkable
class HostStop(Protocol):
    """A worker that knows when the host has cut its attempts off to stop."""

    def host_stopped(self) -> bool: ...


class BreakerCappedError(Exception):
    """The breaker's budget ran out before it reported."""


class Worker(Protocol):
    def work(self, assignment: Assignment) -> TaskResult: ...


@runtime_checkable
class Planner(Protocol):
    """A worker that can plan the split of a task too big for one attempt. The assignment holds
    the task, a read-only tree, and the check output of its attempts; the plan is all it returns."""

    def plan(self, assignment: Assignment) -> SplitPlan: ...


@runtime_checkable
class Breaker(Protocol):
    """A worker that can try to break an accepted result. The assignment holds a disposable copy
    of the result, the checks and the brief; the probes it tried are all it returns. It raises
    BreakerCappedError when its budget ran out first."""

    def break_result(self, assignment: Assignment) -> BreakerReport: ...


class ReviewCappedError(Exception):
    """The task's budget ran out before the review gave a verdict."""


@runtime_checkable
class Reviewer(Protocol):
    """A worker that can review the diff of a candidate in a fresh context. The assignment holds
    the task, a read-only tree of the candidate, and in `showing` the diff against the attempt's
    base and the checks' results; the verdict is all it returns. It raises ReviewCappedError when
    the task's budget ran out first."""

    def review(self, assignment: Assignment) -> ReviewVerdict: ...

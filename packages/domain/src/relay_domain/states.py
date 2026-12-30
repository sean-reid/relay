"""Run, task, and attempt states and the moves allowed between them."""

from enum import StrEnum


class RunState(StrEnum):
    DRAFT = "draft"
    PREFLIGHT = "preflight"
    READY = "ready"
    NEEDS_INPUT = "needs_input"
    QUEUED = "queued"
    RUNNING = "running"
    VERIFYING = "verifying"
    PUBLISHING = "publishing"
    PAUSED = "paused"
    MERGED = "merged"
    COMPLETED_WITH_PR = "completed_with_pr"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskState(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    VERIFYING = "verifying"
    BLOCKED = "blocked"
    SPLITTING = "splitting"
    ACCEPTED = "accepted"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptState(StrEnum):
    CLAIMED = "claimed"
    RUNNING = "running"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FENCED = "fenced"
    TIMED_OUT = "timed_out"
    CRASHED = "crashed"
    CANCELLED = "cancelled"


class FailureCategory(StrEnum):
    SEMANTIC = "semantic"
    INFRASTRUCTURE = "infrastructure"
    PROVIDER = "provider"
    BUDGET = "budget"
    TIMEOUT = "timeout"
    REVIEW = "review"


RUN_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.DRAFT: frozenset({RunState.PREFLIGHT, RunState.CANCELLED}),
    RunState.PREFLIGHT: frozenset({RunState.READY, RunState.NEEDS_INPUT, RunState.CANCELLED}),
    RunState.READY: frozenset({RunState.QUEUED, RunState.PREFLIGHT, RunState.CANCELLED}),
    RunState.NEEDS_INPUT: frozenset(
        {RunState.QUEUED, RunState.PREFLIGHT, RunState.PAUSED, RunState.CANCELLED}
    ),
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.PAUSED, RunState.CANCELLED}),
    RunState.RUNNING: frozenset(
        {
            RunState.VERIFYING,
            RunState.NEEDS_INPUT,
            RunState.PAUSED,
            RunState.QUEUED,
            RunState.INCOMPLETE,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.VERIFYING: frozenset(
        {
            RunState.RUNNING,
            RunState.PUBLISHING,
            RunState.NEEDS_INPUT,
            RunState.PAUSED,
            RunState.INCOMPLETE,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.PUBLISHING: frozenset(
        {
            RunState.MERGED,
            RunState.COMPLETED_WITH_PR,
            RunState.VERIFYING,
            RunState.NEEDS_INPUT,
            RunState.PAUSED,
            RunState.INCOMPLETE,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.PAUSED: frozenset({RunState.QUEUED, RunState.CANCELLED}),
    RunState.MERGED: frozenset(),
    RunState.COMPLETED_WITH_PR: frozenset(),
    RunState.INCOMPLETE: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.CANCELLED: frozenset(),
}

TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING: frozenset(
        {TaskState.READY, TaskState.SPLITTING, TaskState.ACCEPTED, TaskState.CANCELLED}
    ),
    TaskState.READY: frozenset({TaskState.RUNNING, TaskState.BLOCKED, TaskState.CANCELLED}),
    TaskState.RUNNING: frozenset(
        {
            TaskState.VERIFYING,
            TaskState.READY,
            TaskState.BLOCKED,
            TaskState.SPLITTING,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.VERIFYING: frozenset(
        {
            TaskState.ACCEPTED,
            TaskState.READY,
            TaskState.BLOCKED,
            TaskState.SPLITTING,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.BLOCKED: frozenset(
        {TaskState.READY, TaskState.SPLITTING, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.SPLITTING: frozenset(
        {TaskState.ACCEPTED, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.ACCEPTED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.CANCELLED: frozenset(),
}

ATTEMPT_TRANSITIONS: dict[AttemptState, frozenset[AttemptState]] = {
    AttemptState.CLAIMED: frozenset(
        {AttemptState.RUNNING, AttemptState.FENCED, AttemptState.CRASHED, AttemptState.CANCELLED}
    ),
    AttemptState.RUNNING: frozenset(
        {
            AttemptState.SUBMITTED,
            AttemptState.FENCED,
            AttemptState.TIMED_OUT,
            AttemptState.CRASHED,
            AttemptState.CANCELLED,
        }
    ),
    AttemptState.SUBMITTED: frozenset(
        {
            AttemptState.ACCEPTED,
            AttemptState.REJECTED,
            AttemptState.FENCED,
            AttemptState.CANCELLED,
        }
    ),
    AttemptState.ACCEPTED: frozenset(),
    AttemptState.REJECTED: frozenset(),
    AttemptState.FENCED: frozenset(),
    AttemptState.TIMED_OUT: frozenset(),
    AttemptState.CRASHED: frozenset(),
    AttemptState.CANCELLED: frozenset(),
}


CARRIED = (RunState.QUEUED, RunState.RUNNING, RunState.VERIFYING)


def is_terminal(state: RunState | TaskState | AttemptState) -> bool:
    if isinstance(state, RunState):
        return not RUN_TRANSITIONS[state]
    if isinstance(state, TaskState):
        return not TASK_TRANSITIONS[state]
    return not ATTEMPT_TRANSITIONS[state]

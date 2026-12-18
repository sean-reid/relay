"""Ending a run's open work from its records alone: cancel its tasks and close their questions."""

import sys
from collections.abc import Callable
from datetime import datetime

from relay_controller.kept import SETTLED, unchecked
from relay_domain.events import Actor, ActorKind
from relay_domain.leases import Lease
from relay_domain.states import AttemptState, TaskState, is_terminal
from relay_domain.tasks import TaskRecord
from relay_store.records import Records

VERIFIER = Actor(kind=ActorKind.VERIFIER, id="local")
OPEN = (TaskState.RUNNING, TaskState.VERIFYING)


def let_go(lease: Lease, now: datetime) -> Lease:
    """End a lease when its attempt ends. The record stays, so the next token is higher."""
    return lease if not lease.live(now) else lease.model_copy(update={"expires_at": now})


def cancel_tasks(
    records: Records,
    run_id: str,
    blocker: str,
    actor: Actor,
    clock: Callable[[], datetime],
    after: Callable[[TaskRecord], None] = lambda moved: None,
) -> None:
    """Cancel every task that is neither accepted nor finished, with `blocker` as the reason.

    `after` hears each task as it was stored. Tasks already cancelled are left as they are, so
    a repeat finishes what a crash left.
    """
    for record in records.tasks(run_id):
        if record.state is TaskState.ACCEPTED or is_terminal(record.state):
            continue
        now = clock()
        for attempt in records.attempts(run_id, record.task_id):
            if unchecked(attempt):
                records.advance(
                    attempt,
                    AttemptState.CANCELLED,
                    actor=actor,
                    at=now,
                    rationale=f"{blocker}; {SETTLED}",
                )
        lease = record.lease
        changed = (
            record if lease is None else record.model_copy(update={"lease": let_go(lease, now)})
        )
        moved = records.advance(
            changed.model_copy(update={"blocker": blocker}),
            TaskState.CANCELLED,
            actor=actor,
            at=now,
            rationale=blocker,
        )
        after(moved)


def close_questions(
    records: Records,
    run_id: str,
    blocker: str,
    answer: str,
    closer: Actor,
    clock: Callable[[], datetime],
) -> None:
    """Answer, as `closer`, each pending question of a task cancelled with `blocker`.

    A damaged question neither holds the clock nor is closed.
    """
    cancelled = {
        task.task_id
        for task in records.tasks(run_id)
        if task.state is TaskState.CANCELLED and task.blocker == blocker
    }
    for question in records.questions(run_id):
        if question.pending and question.task_id in cancelled:
            records.answer_question(question, answer, closer, clock())


def accept_integrated(
    records: Records, run_id: str, mover: Actor, clock: Callable[[], datetime]
) -> None:
    """Move to accepted each open task whose latest attempt was accepted and is on the branch.

    That is where a controller that died between integrating an attempt and accepting its task
    left the task. `mover` makes the move to verifying, as the session does.
    """
    candidate = records.candidate(run_id)
    integrated = set() if candidate is None else {step.attempt_id for step in candidate.integrated}
    for record in records.tasks(run_id):
        if record.state not in OPEN:
            continue
        attempts = records.attempts(run_id, record.task_id)
        last = attempts[-1] if attempts and attempts[-1].number == record.attempts else None
        if last is None or last.state is not AttemptState.ACCEPTED:
            continue
        if last.attempt_id not in integrated or last.result is None:
            continue
        commit = last.result.candidate_commit
        if commit is None:
            continue
        if record.state is TaskState.RUNNING:
            record = records.advance(
                record,
                TaskState.VERIFYING,
                actor=mover,
                at=clock(),
                rationale="a candidate was produced",
            )
        now = clock()
        lease = record.lease
        changes: dict[str, object] = {"accepted_commit": commit}
        if lease is not None:
            changes["lease"] = let_go(lease, now)
        records.advance(
            record.model_copy(update=changes),
            TaskState.ACCEPTED,
            actor=VERIFIER,
            at=now,
            rationale="its attempt was accepted",
        )
        print(
            f"run {run_id}: task {record.task_id} was accepted with no bundle of its commit, so "
            "it cannot be carried into a later run",
            file=sys.stderr,
        )

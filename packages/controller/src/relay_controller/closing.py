"""Ending a run's open work from its records alone: cancel its tasks and close their questions."""

from collections.abc import Callable
from datetime import datetime

from relay_domain.events import Actor
from relay_domain.leases import Lease
from relay_domain.states import TaskState, is_terminal
from relay_domain.tasks import TaskRecord
from relay_store.records import Records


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

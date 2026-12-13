"""Past tasks of known spend, written through the store's own records and evidence."""

import json
from collections.abc import Sequence
from decimal import Decimal

from records_fixture import make_attempt, make_task, move
from relay_domain.evidence import Evidence
from relay_domain.money import ceil_nanos, format_usd, from_nanos
from relay_domain.routes import TOP_CODE
from relay_domain.states import AttemptState, TaskState
from relay_store.backend import Backend

ROUTES = {
    TaskState.PENDING: (),
    TaskState.RUNNING: (TaskState.READY, TaskState.RUNNING),
    TaskState.ACCEPTED: (
        TaskState.READY,
        TaskState.RUNNING,
        TaskState.VERIFYING,
        TaskState.ACCEPTED,
    ),
    TaskState.FAILED: (TaskState.READY, TaskState.RUNNING, TaskState.FAILED),
    TaskState.CANCELLED: (TaskState.CANCELLED,),
}


def finish(
    backend: Backend,
    run_id: str,
    task_id: str,
    spends: Sequence[str],
    state: TaskState = TaskState.ACCEPTED,
    route_policy: str | None = None,
    escalated_after: int | None = None,
    unreadable: bool = False,
) -> None:
    """The task with one attempt per amount of settled spend, moved to `state`.

    `route_policy` says which tier the attempts ran on; attempts after number `escalated_after` ran on
    the top tier at rung 1; `unreadable` damages the cost.
    """
    task = make_task(backend.records, run_id, task_id)
    for number, spent in enumerate(spends, start=1):
        up = escalated_after is not None and number > escalated_after
        attempt = make_attempt(
            backend.records, task, number, TOP_CODE if up else route_policy, int(up)
        )
        for step, onward in enumerate((AttemptState.RUNNING, AttemptState.SUBMITTED)):
            attempt = move(backend.records, attempt, onward, minutes=step)
        move(backend.records, attempt, AttemptState.ACCEPTED, minutes=3)
        nanos = ceil_nanos(Decimal(spent))
        item = Evidence(
            run_id=run_id,
            task_id=task_id,
            attempt_id=attempt.attempt_id,
            number=number,
            model="claude-sonnet-5-5",
            effort="medium",
            max_output_tokens=1000,
            max_turns=10,
            outcome="candidate",
            ledger_nanos=nanos,
            ledger_usd=format_usd(from_nanos(nanos)),
        )
        data = item.model_dump(mode="json")
        if unreadable:
            data["ledger_usd"] = "n/a"
        backend.evidence.write(run_id, task_id, attempt.attempt_id, json.dumps(data).encode())
    for target in ROUTES[state]:
        task = move(backend.records, task, target, minutes=10)

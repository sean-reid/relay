"""Past tasks of known spend, written through the store's own records and evidence."""

from collections.abc import Sequence
from decimal import Decimal

from records_fixture import make_attempt, make_task, move
from relay_domain.evidence import Evidence
from relay_domain.money import ceil_nanos, format_usd, from_nanos
from relay_domain.states import AttemptState, TaskState
from relay_store.backend import Backend

ROUTE = (TaskState.READY, TaskState.RUNNING, TaskState.VERIFYING, TaskState.ACCEPTED)


def finish(
    backend: Backend,
    run_id: str,
    task_id: str,
    spends: Sequence[str],
    state: TaskState = TaskState.ACCEPTED,
    route_policy: str | None = None,
) -> None:
    """The task with one attempt per amount of settled spend, moved to `state`.

    A state before accepted leaves the task where a run in progress holds it.
    """
    task = make_task(backend.records, run_id, task_id)
    for number, spent in enumerate(spends, start=1):
        attempt = make_attempt(backend.records, task, number, route_policy)
        for step, target in enumerate((AttemptState.RUNNING, AttemptState.SUBMITTED)):
            attempt = move(backend.records, attempt, target, minutes=step)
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
        backend.evidence.write(run_id, task_id, attempt.attempt_id, item.model_dump_json().encode())
    for target in ROUTE[: ROUTE.index(state) + 1 if state in ROUTE else 0]:
        task = move(backend.records, task, target, minutes=10)

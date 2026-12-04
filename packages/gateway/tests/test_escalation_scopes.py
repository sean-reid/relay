"""An escalated attempt draws on the run's pool and its task's escalated budget, never on the run's budget."""

import pytest

from relay_gateway.admission import (
    Admitter,
    AttemptBinding,
    escalated_scope,
    month_scope,
    pool_scope,
    run_scope,
    task_scope,
)
from relay_gateway.cost import reservation_nanos
from relay_gateway.ledger import InsufficientFundsError, MemoryLedger
from relay_gateway.pricing import PriceCatalog

TASKS = ("api", "cli", "guide")
POOL = 25_000_000_000
PER_TASK = 12_000_000_000
RUN = 5_000_000_000
USAGE = {"input_tokens": 100, "output_tokens": 100}


def binding(task: str, attempt: int, rung: int) -> AttemptBinding:
    return AttemptBinding(
        run_id="r1",
        task_id=task,
        attempt_id=f"{task}-{attempt}",
        month="2026-11",
        model="standard",
        max_output_tokens=16_000,
        rung=rung,
    )


def test_the_scopes_of_a_rung_one_attempt_are_the_pool_and_the_escalated_budget() -> None:
    assert binding("api", 1, 0).scopes[:3] == (
        month_scope("2026-11"),
        run_scope("r1"),
        task_scope("r1", "api"),
    )
    assert binding("api", 4, 1).scopes == (
        month_scope("2026-11"),
        pool_scope("r1"),
        escalated_scope("r1", "api"),
        "attempt:r1/api/api-4",
    )


def test_settled_escalated_spend_stops_at_the_pool_and_never_touches_the_run_budget(
    catalog: PriceCatalog,
) -> None:
    ledger = MemoryLedger(
        {month_scope("2026-11"): 10**12, run_scope("r1"): RUN, pool_scope("r1"): POOL}
        | {escalated_scope("r1", task): PER_TASK for task in TASKS}
        | {task_scope("r1", task): RUN for task in TASKS}
    )
    admitter = Admitter(ledger, catalog)
    reserve = reservation_nanos(100, 16_000, catalog.price("standard"))
    number = 0
    refused = 0
    for task in TASKS:
        while True:
            number += 1
            attempt = binding(task, number, 1)
            ledger.set_limit(attempt.attempt_scope, PER_TASK)
            try:
                admitter.admit(
                    attempt, f"q{number}", model="standard", prompt_tokens=100, max_tokens=16_000
                )
            except InsufficientFundsError:
                refused += 1
                break
            ledger.mark_sent(f"q{number}")
            admitter.settle(
                attempt,
                f"q{number}",
                response_model="standard",
                usage=USAGE,
                provider_request_id=f"p{number}",
            )
    pool = ledger.allowance(pool_scope("r1"))
    assert refused == len(TASKS)
    assert 0 < pool.settled <= POOL
    assert pool.available < reserve
    assert ledger.allowance(run_scope("r1")).settled == 0
    assert all(ledger.allowance(task_scope("r1", task)).settled == 0 for task in TASKS)
    spent = [ledger.allowance(escalated_scope("r1", task)).settled for task in TASKS]
    assert max(spent) <= PER_TASK
    assert sum(spent) == pool.settled


def test_a_spent_pool_refuses_the_next_escalated_request_and_names_the_pool(
    catalog: PriceCatalog,
) -> None:
    ledger = MemoryLedger(
        {
            month_scope("2026-11"): 10**12,
            pool_scope("r1"): 10,
            escalated_scope("r1", "api"): PER_TASK,
        }
    )
    attempt = binding("api", 1, 1)
    ledger.set_limit(attempt.attempt_scope, PER_TASK)
    with pytest.raises(InsufficientFundsError) as caught:
        Admitter(ledger, catalog).admit(
            attempt, "q1", model="standard", prompt_tokens=100, max_tokens=16_000
        )
    assert caught.value.scope == pool_scope("r1")

"""Runs with attempts and the evidence an attempt leaves, written through the evidence store."""

from idp_fixture import FakeIdp

from api_server import queue_upload
from bundle_fixture import Bundle
from records_fixture import make_attempt, make_task, move
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, from_nanos
from relay_domain.states import AttemptState
from relay_store.backend import Backend

NOW_MONTH = "2026-11"


def nanos(text: str) -> int:
    whole, _, fraction = text.partition(".")
    return int(whole) * 1_000_000_000 + int(fraction.ljust(9, "0"))


def evidence(
    run_id: str,
    task_id: str,
    number: int,
    *,
    model: str = "claude-sonnet-5-5",
    effort: str = "medium",
    settled: str = "0",
    held: str = "0",
    month: str | None = NOW_MONTH,
    outcome: str = "candidate",
    detail: str = "",
) -> Evidence:
    return Evidence(
        run_id=run_id,
        task_id=task_id,
        attempt_id=f"{task_id}-{number}",
        number=number,
        model=model,
        effort=effort,
        max_output_tokens=1000,
        max_turns=10,
        outcome=outcome,
        month=month,
        detail=detail,
        turns=4,
        requests=3,
        input_tokens=1200,
        output_tokens=80,
        ledger_nanos=nanos(settled),
        ledger_usd=format_usd(from_nanos(nanos(settled))),
        held_nanos=nanos(held),
        held_usd=format_usd(from_nanos(nanos(held))),
    )


def keep(cloud: Backend, item: Evidence) -> None:
    cloud.evidence.write(
        item.run_id, item.task_id, item.attempt_id, item.model_dump_json().encode()
    )


def queued(api: str, idp: FakeIdp, bundle: Bundle, key: str) -> str:
    return str(queue_upload(api, idp, key, bundle).json()["run"]["run_id"])


def attempted(
    cloud: Backend,
    run_id: str,
    number: int,
    final: AttemptState = AttemptState.ACCEPTED,
    task_id: str = "rust-implementation",
    minutes: int = 0,
    route_policy: str | None = None,
    rung: int = 0,
) -> None:
    """Attempt `number` of the task, moved to `final`. The task record is made on the first."""
    held = {task.task_id for task in cloud.records.tasks(run_id)}
    task = (
        next(item for item in cloud.records.tasks(run_id) if item.task_id == task_id)
        if task_id in held
        else make_task(cloud.records, run_id, task_id)
    )
    attempt = make_attempt(cloud.records, task, number, route_policy, rung)
    for step, target in enumerate((AttemptState.RUNNING, AttemptState.SUBMITTED, final)):
        attempt = move(cloud.records, attempt, target, minutes=minutes + step)

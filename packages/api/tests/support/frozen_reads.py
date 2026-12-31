"""Frozen copies of the readers as they stood before digests: the report's cells and costs, the
escalation pool, and the budget's counting. Tests use them as the other side of a comparison, so
a change to the live readers cannot move both sides. Do not edit."""

import re
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from relay_domain.escalation import FINISHED, EscalatedTask, pool_standing
from relay_domain.evidence import Evidence
from relay_domain.manifest import Escalation, RunManifest
from relay_domain.money import ceil_nanos, format_usd, from_nanos, to_nanos
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.evidence import (
    FAILED,
    PROVISIONAL_DETAIL,
    UNAVAILABLE,
    EvidenceStore,
    names,
    reading,
)

EVIDENCE_COUNTS = ("turns", "requests", "input_tokens", "output_tokens")


EVIDENCE_TEXT = ("model", "effort")


USD = re.compile(r"\d{1,15}\.\d{2,12}")


def _settled(attempt: AttemptRecord, metered: dict[tuple[str, str], dict[str, Any]]) -> int:
    """The attempt's settled cost in nanodollars, rounded as the run summary rounds it."""
    cost = (metered.get((attempt.task_id, attempt.attempt_id)) or {}).get("ledger_usd")
    return ceil_nanos(Decimal(cost)) if cost else 0


def _spent(
    data: dict[tuple[str, str], dict[str, Any]], run_id: str, attempt: AttemptRecord
) -> int | None:
    """What the attempt's final evidence says it cost, settled and held funds together, as the
    controller reads it; None when the evidence is absent, another attempt's, provisional or damaged."""
    found = data.get((attempt.task_id, attempt.attempt_id))
    if found is None or not names(found, run_id, attempt.task_id, attempt.attempt_id):
        return None
    if found.get("detail") == PROVISIONAL_DETAIL:
        return None
    settled, held = found.get("ledger_nanos"), found.get("held_nanos", 0)
    if any(
        not isinstance(each, int) or isinstance(each, bool) or each < 0 for each in (settled, held)
    ):
        return None
    return int(settled) + int(held)  # type: ignore[arg-type]


def _pool(
    manifest: RunManifest,
    block: Escalation,
    attempts: dict[str, tuple[AttemptRecord, ...]],
    held: dict[str, TaskRecord],
    data: dict[tuple[str, str], dict[str, Any]],
    metered: dict[tuple[str, str], dict[str, Any]],
    run_id: str,
) -> dict[str, Any]:
    """The escalation settings and the pool, and each task's escalation.

    The pool's committed and free figures come from `pool_standing`, the function the controller
    checks before it escalates a task. A task's spend before and after escalation is settled spend
    only, split by the `rung` its attempt record carries, whatever its evidence says.
    """
    tasks: dict[str, dict[str, Any]] = {}
    escalated: list[EscalatedTask] = []
    for task in manifest.tasks:
        mine = attempts[task.id]
        record = held.get(task.id)
        above = [attempt for attempt in mine if attempt.rung]
        spent = [0, 0]
        for attempt in mine:
            spent[1 if attempt.rung else 0] += _settled(attempt, metered)
        first = min((attempt.number for attempt in above), default=None)
        moved = bool(above) or bool(record and record.rung)
        tasks[task.id] = {
            "rung": record.rung if record else 0,
            "escalated": moved,
            "escalated_on_attempt": first,
            "rung_0_usd": format_usd(from_nanos(spent[0])),
            "rung_1_usd": format_usd(from_nanos(spent[1])),
        }
        if moved:
            done = bool(record and record.state in FINISHED)
            costs = [_spent(data, run_id, attempt) for attempt in above] if done else []
            total = (
                None if any(each is None for each in costs) else sum(each or 0 for each in costs)
            )
            escalated.append(EscalatedTask(done, total))
    pool = manifest.budget.escalation_model_usd or Decimal(0)
    standing = pool_standing(to_nanos(pool), to_nanos(block.task_budget_usd), escalated)
    committed, free = standing.committed_nanos, standing.free_nanos
    return {
        "run": {
            "to": block.to,
            "task_budget_usd": format_usd(block.task_budget_usd),
            "max_attempts": block.max_attempts,
            "pool_usd": format_usd(pool),
            "committed_usd": None if committed is None else format_usd(from_nanos(committed)),
            "free_usd": None if free is None else format_usd(from_nanos(free)),
            "over_committed": standing.over_committed,
            "can_escalate": standing.can_escalate,
        },
        "tasks": tasks,
    }


def evidence_data(evidence: EvidenceStore, run_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    """Each attempt's evidence object as stored, keyed by the task and attempt ids inside it."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    with reading(evidence.read_all(run_id)) as items:
        for item in items:
            data = item.data
            if data is None:
                if item.reason == UNAVAILABLE:
                    raise StoreUnavailableError(
                        "some of the records of what was done in this run could not be read"
                    )
                if item.reason == FAILED:
                    raise StoreError(
                        "some of the records of what was done in this run could not be read"
                    )
                continue
            task, attempt = data.get("task_id"), data.get("attempt_id")
            if isinstance(task, str) and isinstance(attempt, str):
                found[task, attempt] = data
    return found


def _fields(data: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for name in EVIDENCE_TEXT:
        value = data.get(name)
        fields[name] = value if isinstance(value, str) else None
    for name in EVIDENCE_COUNTS:
        value = data.get(name)
        counted = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        fields[name] = value if counted else None
    replaced = data.get("subject_replaced")
    fields["subject_replaced"] = replaced if isinstance(replaced, bool) else None
    cost = data.get("ledger_usd")
    fields["ledger_usd"] = cost if isinstance(cost, str) and USD.fullmatch(cost) else None
    return fields


def counted(evidence: EvidenceStore, month: str, now: str) -> tuple[list[Evidence], int]:
    """The month's usable records and the number that could not be used.

    Evidence that could not be read right now raises, so a total never goes out with spend
    missing. A record with no month counts toward the current month only, as it does for the
    worker's limit.
    """
    items: list[Evidence] = []
    unusable = 0
    with reading(evidence.read_every()) as every:
        for found in every:
            if found.data is None:
                if found.reason == UNAVAILABLE:
                    raise StoreUnavailableError("some records of what was done could not be read")
                if found.reason == FAILED:
                    raise StoreError("some records of what was done could not be read")
                unusable += 1
                continue
            try:
                item = Evidence.model_validate(found.data)
            except ValidationError:
                unusable += 1
                continue
            if item.counts_toward(month, unstamped=month == now):
                items.append(item)
    return items, unusable

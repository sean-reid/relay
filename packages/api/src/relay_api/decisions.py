"""Which model and effort each attempt got, and how it turned out."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter
from pydantic_core import to_jsonable_python

from relay_api.deps import Services, Stores
from relay_api.pool import fan_out
from relay_api.runs import DEFAULT_LIMIT, Limit, known_run
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord
from relay_domain.tasks import attempt_route_policy
from relay_store.report import attempt_evidence

router = APIRouter()
CHOSEN_BY = "static_table"
NO_EVIDENCE: dict[str, Any] = dict.fromkeys(
    ("model", "effort", "turns", "requests", "input_tokens", "output_tokens", "ledger_usd")
)


Dated = tuple[datetime, str, dict[str, Any]]


def run_decisions(stores: Services, run: RunRecord, manifest: RunManifest) -> list[Dated]:
    """Every attempt of one run with the time and attempt id it sorts on."""
    policies = {task.id: task.route_policy for task in manifest.tasks}
    metered = attempt_evidence(stores.evidence, run.run_id)
    tasks = stores.records.tasks(run.run_id)
    attempts = stores.records.attempts_by_task(run.run_id, [task.task_id for task in tasks])
    rows: list[Dated] = []
    for task in tasks:
        for attempt in attempts[task.task_id]:
            policy = policies.get(attempt.task_id)
            used = metered.get((attempt.task_id, attempt.attempt_id), NO_EVIDENCE)
            row = {
                "run_id": run.run_id,
                "project_id": run.project_id,
                "task_id": attempt.task_id,
                "attempt_id": attempt.attempt_id,
                "number": attempt.number,
                "state": attempt.state.value,
                "route_policy": attempt_route_policy(attempt, policy),
                "rung": attempt.rung,
                "escalated_from": policy if attempt.rung else None,
                "model": used["model"],
                "effort": used["effort"],
                "chosen_by": CHOSEN_BY,
                "turns": used["turns"],
                "requests": used["requests"],
                "input_tokens": used["input_tokens"],
                "output_tokens": used["output_tokens"],
                "ledger_usd": used["ledger_usd"],
                "detail": attempt.detail,
                "at": to_jsonable_python(attempt.updated_at),
            }
            rows.append((attempt.updated_at, attempt.attempt_id, row))
    return rows


def newest_first(rows: list[Dated]) -> list[dict[str, Any]]:
    """The rows by time then attempt id, latest first, sorted on the datetime and not its text."""
    return [row for _, _, row in sorted(rows, key=lambda row: row[:2], reverse=True)]


@router.get("/decisions")
def list_decisions(
    stores: Stores, limit: Limit = DEFAULT_LIMIT, before: str | None = None
) -> dict[str, Any]:
    """A page covers the runs `GET /runs` would give, so it holds more or fewer than `limit`
    attempts; evidence is read only for those runs."""
    page = stores.records.runs(limit, before)
    revisions = list(dict.fromkeys(run.input_revision for run in page.runs))
    manifests = dict(zip(revisions, fan_out(stores.inputs.manifest, revisions), strict=True))
    found = fan_out(
        lambda run: run_decisions(stores, run, manifests[run.input_revision]), page.runs
    )
    rows = [row for run_rows in found for row in run_rows]
    body: dict[str, Any] = {"items": newest_first(rows), "next": page.next}
    if page.damaged:
        body["damaged"] = list(page.damaged)
    return body


@router.get("/runs/{run_id}/decisions")
def get_run_decisions(run_id: str, stores: Stores) -> dict[str, Any]:
    run = stores.records.run(known_run(stores, run_id))
    rows = run_decisions(stores, run, stores.inputs.manifest(run.input_revision))
    return {"items": newest_first(rows), "next": None}

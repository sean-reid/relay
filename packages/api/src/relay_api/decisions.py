"""Which model and effort each attempt got, and how it turned out."""

import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter
from pydantic_core import to_jsonable_python

from relay_api.deps import Services, Stores
from relay_api.runs import DEFAULT_LIMIT, Limit, known_run
from relay_domain.runs import RunRecord
from relay_store.report import attempt_evidence

router = APIRouter()
WORKERS = 8
CHOSEN_BY = "static_table"
NO_EVIDENCE: dict[str, Any] = dict.fromkeys(
    ("model", "effort", "turns", "requests", "input_tokens", "output_tokens", "ledger_usd")
)


def run_decisions(stores: Services, run: RunRecord) -> list[dict[str, Any]]:
    """Every attempt of one run, newest first."""
    manifest = stores.inputs.manifest(run.input_revision)
    policies = {task.id: task.route_policy for task in manifest.tasks}
    metered = attempt_evidence(stores.evidence, run.run_id)
    rows: list[dict[str, Any]] = []
    for task in stores.records.tasks(run.run_id):
        for attempt in stores.records.attempts(run.run_id, task.task_id):
            used = metered.get((attempt.task_id, attempt.attempt_id), NO_EVIDENCE)
            rows.append(
                {
                    "run_id": run.run_id,
                    "project_id": run.project_id,
                    "task_id": attempt.task_id,
                    "attempt_id": attempt.attempt_id,
                    "number": attempt.number,
                    "state": attempt.state.value,
                    "route_policy": policies.get(attempt.task_id),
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
            )
    return newest_first(rows)


def newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (row["at"], row["attempt_id"]), reverse=True)


@router.get("/decisions")
def list_decisions(
    stores: Stores, limit: Limit = DEFAULT_LIMIT, before: str | None = None
) -> dict[str, Any]:
    """A page covers the runs `GET /runs` would give, so it holds more or fewer than `limit`
    attempts; evidence is read only for those runs."""
    page = stores.records.runs(limit, before)
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [
            pool.submit(contextvars.copy_context().run, run_decisions, stores, run)
            for run in page.runs
        ]
        rows = [row for job in jobs for row in job.result()]
    return {"items": newest_first(rows), "next": page.next}


@router.get("/runs/{run_id}/decisions")
def get_run_decisions(run_id: str, stores: Stores) -> dict[str, Any]:
    run = stores.records.run(known_run(stores, run_id))
    return {"items": run_decisions(stores, run), "next": None}

"""What finished tasks of past runs cost, for the estimate an owner reads before submitting."""

from typing import Annotated, Any

from fastapi import APIRouter, Query

from relay_api.deps import Stores
from relay_api.pool import fan_out
from relay_domain.estimate import SpentHistory
from relay_store.history import RUNS_READ_MAX, run_rows

router = APIRouter()
Runs = Annotated[int, Query(ge=1, le=RUNS_READ_MAX)]


@router.get("/history/spend")
def spend(stores: Stores, runs: Runs = RUNS_READ_MAX) -> dict[str, Any]:
    """Settled spend per finished task and route policy of the newest `runs` runs. Reads records
    and evidence only; a run that cannot be loaded is left out."""
    page = stores.records.runs(runs, None)
    found = fan_out(
        lambda run_id: run_rows(stores.records, stores.inputs, stores.evidence, run_id),
        [run.run_id for run in page.runs],
    )
    history = SpentHistory(
        runs_read=len(page.runs), items=tuple(row for rows in found for row in rows)
    )
    return history.model_dump(mode="json")

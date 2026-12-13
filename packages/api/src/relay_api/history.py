"""What finished tasks of past runs cost, for the estimate an owner reads before submitting."""

from typing import Annotated, Any

from fastapi import APIRouter, Query

from relay_api.deps import Stores
from relay_api.pool import fan_out
from relay_store.history import RUNS_READ_MAX, spent_history

router = APIRouter()
Runs = Annotated[int, Query(ge=1, le=RUNS_READ_MAX)]


@router.get("/history/spend")
def spend(stores: Stores, runs: Runs = RUNS_READ_MAX) -> dict[str, Any]:
    """Settled spend of each accepted or failed task of the newest `runs` runs, over every
    attempt, filed under the route policy its manifest gave it.

    A run whose records or evidence cannot be read is left out, and so is every run not reached
    when the request's time is spent; `runs_read` counts the runs that were read.
    """
    history = spent_history(stores.records, stores.inputs, stores.evidence, runs, each=fan_out)
    return history.model_dump(mode="json")

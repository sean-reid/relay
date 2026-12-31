"""What finished tasks of past runs cost, and what an earlier run holds to carry from."""

from typing import Annotated, Any

from fastapi import APIRouter, Query

from relay_api.deps import Stores
from relay_api.pool import fan_out
from relay_api.runs import known_run
from relay_store.carry import read_earlier
from relay_store.history import RUNS_READ_MAX, spent_history

router = APIRouter()
Runs = Annotated[int, Query(ge=1, le=RUNS_READ_MAX)]
Repository = Annotated[str | None, Query(max_length=200)]


@router.get("/history/spend")
def spend(
    stores: Stores, runs: Runs = RUNS_READ_MAX, repository: Repository = None
) -> dict[str, Any]:
    """Settled spend of each accepted or failed task of the newest `runs` runs, over every
    attempt, filed under the route policy its manifest gave it.

    A run whose records or evidence cannot be read is left out, and so is every run not reached
    when the request's time is spent; `runs_read` counts the runs that were read. With
    `repository`, `advice_sends` says whether a submit for it goes to the classification service.
    """
    history = spent_history(stores.records, stores.inputs, stores.evidence, runs, each=fan_out)
    if repository is None:
        return history.model_dump(mode="json", exclude={"advice_sends"})
    sends = stores.advisor is not None and stores.advisor.sends(repository)
    return history.model_copy(update={"advice_sends": sends}).model_dump(mode="json")


@router.get("/runs/{run_id}/carry-basis")
def carry_basis(stores: Stores, run_id: str) -> dict[str, Any]:
    """What a new run needs of this run to take over its accepted tasks: its manifest, checks
    and file list, its task records, where each accepted commit came from and what each settled
    on. No bundle bytes; the controller restores those when the run starts.
    """
    earlier = read_earlier(
        stores.records, stores.inputs, stores.evidence, known_run(stores, run_id)
    )
    return earlier.model_dump(mode="json")

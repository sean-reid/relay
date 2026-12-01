"""What the worker is doing, read from the store's lifecycle record and control alone."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter

from relay_api.deps import Stores
from relay_domain.worker_status import worker_status
from relay_store.errors import DamagedControlError, DamagedLifecycleError

router = APIRouter()


@router.get("/worker")
def get_worker(stores: Stores) -> dict[str, Any]:
    """One state: working, asleep, silent or none, with the facts that state has.

    A control that cannot be read is treated as a hold, so a sleep reads as waiting on the owner.
    A lifecycle record that cannot be read is reported as none; the loop writes it again.
    """
    try:
        record = stores.lifecycle.read()
    except DamagedLifecycleError:
        record = None
    try:
        control = stores.control.store_control()
    except DamagedControlError:
        control = None
    return worker_status(record, control, datetime.now(UTC)).model_dump(mode="json")

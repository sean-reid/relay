"""What the worker is doing, read from the store's lifecycle record, control and last start request."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter

from relay_api.deps import Stores
from relay_domain.worker_status import worker_status
from relay_store.errors import DamagedControlError, DamagedLifecycleError, StoreError

router = APIRouter()


@router.get("/worker")
def get_worker(stores: Stores) -> dict[str, Any]:
    """One state: starting, working, asleep, silent or none, with the facts that state has.

    A control that cannot be read is treated as a hold, so a sleep reads as waiting on the owner.
    A lifecycle record that cannot be read is reported as none; the loop writes it again. A slots
    item that is missing or cannot be read shows no slots.
    """
    try:
        record = stores.lifecycle.read()
    except DamagedLifecycleError:
        record = None
    try:
        control = stores.control.store_control()
    except DamagedControlError:
        control = None
    try:
        listed = stores.lifecycle.slots()
    except StoreError:
        listed = None
    return worker_status(
        record, control, datetime.now(UTC), stores.lifecycle.requested_start(), listed
    ).model_dump(mode="json")

"""The owner's requests to pause, resume, or cancel a run, or to hold the whole store.

The API records a request; the controller applies it later. Nothing here moves a run.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from relay_api.deps import Owner, Stores
from relay_api.reports import control_view
from relay_api.runs import known_record
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind

router = APIRouter()


def _actor(owner: Owner) -> Actor:
    return Actor(kind=ActorKind.OWNER, id=owner.subject)


def _ask(
    run_id: str, wanted: Wanted, stores: Stores, owner: Owner, *, nudge: bool = True
) -> JSONResponse:
    run = known_record(stores, run_id)
    decided = stores.control.request(run.run_id, wanted, _actor(owner), datetime.now(UTC))
    if nudge and decided.changed:
        stores.nudge()
    return JSONResponse(control_view(decided.control, run.state), 202 if decided.changed else 200)


def _hold(paused: bool, stores: Stores, owner: Owner) -> JSONResponse:
    decided = stores.control.set_store(paused, _actor(owner), datetime.now(UTC))
    if not paused and decided.changed:
        stores.nudge()
    return JSONResponse(decided.control.model_dump(mode="json"), 202 if decided.changed else 200)


@router.post("/runs/{run_id}/pause")
def pause(run_id: str, stores: Stores, owner: Owner) -> JSONResponse:
    return _ask(run_id, Wanted.PAUSED, stores, owner, nudge=False)


@router.post("/runs/{run_id}/resume")
def resume(run_id: str, stores: Stores, owner: Owner) -> JSONResponse:
    return _ask(run_id, Wanted.RUNNING, stores, owner)


@router.post("/runs/{run_id}/cancel")
def cancel(run_id: str, stores: Stores, owner: Owner) -> JSONResponse:
    return _ask(run_id, Wanted.CANCELLED, stores, owner)


@router.get("/control")
def store_control(stores: Stores) -> dict[str, Any]:
    return stores.control.store_control().model_dump(mode="json")


@router.post("/control/pause")
def pause_store(stores: Stores, owner: Owner) -> JSONResponse:
    return _hold(True, stores, owner)


@router.post("/control/resume")
def resume_store(stores: Stores, owner: Owner) -> JSONResponse:
    return _hold(False, stores, owner)

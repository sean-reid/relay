"""What the owner tells a running task. Only the owner reaches this route, with a credential;
no link carries a hint."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_api.runs import known_run
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_domain.hints import HintRefusedError
from relay_store import hinting

router = APIRouter()
_STATUS = {"unknown_task": 404, "task_not_running": 409, "task_split": 409}


class HintBody(Contract):
    text: Any


@router.post("/runs/{run_id}/tasks/{task_id}/hints")
def give(run_id: str, task_id: str, body: HintBody, stores: Stores, owner: Owner) -> JSONResponse:
    """Store a hint. The task's next attempt starts with it; no running attempt takes one."""
    known = known_run(stores, run_id)
    try:
        if not isinstance(body.text, str):
            raise HintRefusedError("invalid_hint", "The hint is not text.")
        hint = hinting.give(
            stores.records,
            stores.inputs,
            known,
            task_id,
            body.text,
            Actor(kind=ActorKind.OWNER, id=owner.subject),
            datetime.now(UTC),
        )
    except HintRefusedError as error:
        raise ApiError(_STATUS.get(error.code, 422), error.code, str(error)) from None
    stores.nudge()
    return JSONResponse({"hint": hint.model_dump(mode="json")}, 201)

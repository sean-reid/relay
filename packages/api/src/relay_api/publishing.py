"""The owner's request to publish a run. The API records it; the machine holding the repository acts."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt

from relay_api.deps import Owner, Stores
from relay_api.runs import known_run
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind, StaleVersionError

router = APIRouter()


class PublishBody(Contract):
    expected_version: StrictInt = Field(ge=0)


@router.post("/runs/{run_id}/publish")
def request_publish(run_id: str, body: PublishBody, stores: Stores, owner: Owner) -> JSONResponse:
    run = stores.records.run(known_run(stores, run_id))
    if run.version != body.expected_version:
        raise StaleVersionError(body.expected_version, run.version)
    actor = Actor(kind=ActorKind.OWNER, id=owner.subject)
    asked = stores.records.request_publish(run, actor, datetime.now(UTC))
    payload: dict[str, Any] = {
        "run": run.model_dump(mode="json"),
        "publish_request": asked.request.model_dump(mode="json"),
    }
    return JSONResponse(payload, 202 if asked.created else 200)

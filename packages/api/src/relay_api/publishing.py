"""The owner's request to publish a run. The API records it; the machine holding the repository acts."""

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt

from relay_api.advice import ssm_client
from relay_api.deps import Owner, Stores
from relay_api.nudge import FUNCTION
from relay_api.runs import known_run
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_domain.identifiers import Repository
from relay_store.repository_list import PARAMETER_VARIABLE, RepositoryList

router = APIRouter()
LOG = logging.getLogger("relay_api")


def unreadable() -> frozenset[str] | None:
    return None


def listed_repositories(
    environ: Mapping[str, str],
) -> Callable[[], frozenset[str] | None] | None:
    """The token function's list of repositories, read from the parameter named by
    RELAY_BROKER_REPOSITORIES_PARAMETER on every call, None when it cannot be read. With neither
    that nor a worker's lifecycle function named, there is no token function and no list to read,
    and this is None itself."""
    parameter = environ.get(PARAMETER_VARIABLE, "").strip()
    if not parameter:
        return unreadable if environ.get(FUNCTION, "").strip() else None

    def read() -> frozenset[str] | None:
        try:
            return RepositoryList(ssm_client(), parameter).read()[0]
        except Exception as error:
            LOG.warning("could not read the list of repositories: %s", type(error).__name__)
            return None

    return read


@router.get("/repositories/publishing")
def publishing_allowed(
    stores: Stores, owner: Owner, repository: Annotated[Repository, Query()]
) -> dict[str, Any]:
    """Whether the token function would issue a token for `repository` as its list stands.
    `allowed` is null when that cannot be told, and `configured` is false when this install has
    no list at all. The function compares spellings exactly, so `listed_as` names an entry that
    differs from `repository` in case alone."""
    listed = None if stores.repositories is None else stores.repositories()
    if listed is None:
        return {
            "repository": repository,
            "configured": stores.repositories is not None,
            "allowed": None,
            "listed_as": None,
        }
    allowed = repository in listed
    near = sorted(entry for entry in listed if entry.casefold() == repository.casefold())
    return {
        "repository": repository,
        "configured": True,
        "allowed": allowed,
        "listed_as": near[0] if near and not allowed else None,
    }


class PublishBody(Contract):
    expected_version: StrictInt = Field(ge=0)


@router.post("/runs/{run_id}/publish")
def request_publish(run_id: str, body: PublishBody, stores: Stores, owner: Owner) -> JSONResponse:
    run = stores.records.run(known_run(stores, run_id))
    actor = Actor(kind=ActorKind.OWNER, id=owner.subject)
    asked = stores.records.request_publish(
        run.model_copy(update={"version": body.expected_version}), actor, datetime.now(UTC)
    )
    if asked.created:
        stores.nudge()
    payload: dict[str, Any] = {
        "run": run.model_dump(mode="json"),
        "publish_request": asked.request.model_dump(mode="json"),
    }
    return JSONResponse(payload, 202 if asked.created else 200)

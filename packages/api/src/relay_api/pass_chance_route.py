"""POST /advice/estimate."""

from typing import Any

from fastapi import APIRouter

from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_api.pass_chance import PassChanceRequest
from relay_domain.bundle import BRIEF_FILE

router = APIRouter()


@router.post("/advice/estimate")
def estimate(body: PassChanceRequest, stores: Stores, owner: Owner) -> dict[str, Any]:
    """The chance of an accepted result for each code or proof task of `manifest`, on each tier.

    The manifest and brief come from the caller, who is signed in as the owner. Only a repository
    on the routing list is asked about, and what goes to the service is what the advice questions
    take of them (the brief cut to its limit, and each task's kind, environment, goal and
    writable paths); no held-out check, source or file of the bundle is sent. An ask that reaches
    the service counts toward the owner's daily limit and answers 429 when it is used.
    """
    if stores.pass_chance is None:
        raise ApiError(
            404, "pass_chance_off", "Pass chances are not turned on for this deployment."
        )
    if body.manifest.brief != BRIEF_FILE:
        raise ApiError(400, "malformed_request", f"The manifest's brief must be {BRIEF_FILE}.")
    return stores.pass_chance.reply(
        body.manifest, body.brief, owner.subject, stores.records
    ).model_dump(mode="json")

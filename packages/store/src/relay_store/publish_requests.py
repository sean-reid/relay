"""What both stores decide the same way about a request to publish."""

from dataclasses import dataclass
from datetime import datetime

from relay_domain.events import Actor, StaleVersionError
from relay_domain.publishing import PublishRequest, awaits_owner, is_late_problem
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.errors import NotPublishingError, StoreError


@dataclass(frozen=True)
class Requested:
    request: PublishRequest
    created: bool


def decide(
    stored: RunRecord, run: RunRecord, held: PublishRequest | None, actor: Actor, at: datetime
) -> Requested:
    """The request a caller who read `run` gets, given the run as stored and the request held.

    A request made at this run version and still pending is returned as it is. Any other, or
    none, makes a new one.
    """
    if stored.version != run.version:
        raise StaleVersionError(run.version, stored.version)
    if stored.state is not RunState.PUBLISHING:
        raise NotPublishingError(f"run {run.run_id} is {stored.state.value}, not publishing")
    if held is not None and held.pending and held.run_version == run.version:
        return Requested(held, False)
    request = PublishRequest(
        schema_version="1.0",
        run_id=run.run_id,
        requested_by=actor,
        requested_at=at,
        run_version=run.version,
    )
    return Requested(request, True)


def failure(
    held: PublishRequest | None, seen: PublishRequest, problem: str, at: datetime
) -> PublishRequest:
    """`seen` marked failed, or the request held now when it is no longer the one `seen`."""
    if held is None:
        raise StoreError(f"run {seen.run_id} has no publish request")
    final = is_late_problem(problem) or awaits_owner(problem)
    if held != seen or (not seen.pending and not final):
        return held
    return PublishRequest.model_validate(
        {**seen.model_dump(), "problem": problem, "attempted_at": at}
    )

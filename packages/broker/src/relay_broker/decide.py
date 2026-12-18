"""Whether to hand out a token, from facts already read. Nothing here reads or writes."""

from dataclasses import dataclass
from enum import StrEnum

from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.dynamo_broker import Counters, recent_stamps, trusted_run_at

PER_RUN_SECONDS = 600
HOURLY_LIMIT = 10
MAX_HOURLY_LIMIT = 60
WINDOW_SECONDS = 3600


class Refusal(StrEnum):
    BAD_REQUEST = "bad_request"
    NO_RUN = "no_run"
    WRONG_STATE = "wrong_state"
    NO_REQUEST = "no_request"
    STALE_REQUEST = "stale_request"
    MANIFEST_HASH = "manifest_hash"
    MANIFEST_REPOSITORY = "manifest_repository"
    REPOSITORY_NOT_LISTED = "repository_not_listed"
    REPOSITORIES_UNREADABLE = "repositories_unreadable"
    COUNTER_UNREADABLE = "counter_unreadable"
    RUN_LIMIT = "run_limit"
    HOURLY_LIMIT = "hourly_limit"
    STORE_UNREADABLE = "store_unreadable"
    KEY_UNREADABLE = "key_unreadable"
    NO_APP = "no_app"
    MINT_FAILED = "mint_failed"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True)
class Manifest:
    """What the manifest kept under the run's input revision says about itself."""

    sha256: str
    repository: str


@dataclass(frozen=True)
class Facts:
    """What the store holds. `manifest` is None when none is kept or it does not parse, and
    `counters` is None when they cannot be read. `allowed` is None when the list of repositories
    cannot be read."""

    run: RunRecord | None
    request: PublishRequest | None
    manifest: Manifest | None
    counters: Counters | None
    allowed: frozenset[str] | None
    now: int
    hourly_limit: int = HOURLY_LIMIT


def decide(facts: Facts) -> Refusal | None:
    """The first rule the request fails, or None when a token may be issued.

    The request counts if it was made at the run's current version, pending or failed: the
    controller retries a failed one, and a retry needs a token.
    """
    run = facts.run
    if run is None:
        return Refusal.NO_RUN
    if run.state is not RunState.PUBLISHING:
        return Refusal.WRONG_STATE
    if facts.request is None:
        return Refusal.NO_REQUEST
    if facts.request.run_version != run.version:
        return Refusal.STALE_REQUEST
    if facts.manifest is None or facts.manifest.sha256 != run.manifest_sha256:
        return Refusal.MANIFEST_HASH
    if facts.manifest.repository != run.repository:
        return Refusal.MANIFEST_REPOSITORY
    if facts.allowed is None:
        return Refusal.REPOSITORIES_UNREADABLE
    if run.repository not in facts.allowed:
        return Refusal.REPOSITORY_NOT_LISTED
    counters = facts.counters
    if counters is None:
        return Refusal.COUNTER_UNREADABLE
    run_at = trusted_run_at(counters, facts.now)
    if run_at is not None and facts.now - run_at < PER_RUN_SECONDS:
        return Refusal.RUN_LIMIT
    if len(recent_stamps(counters, facts.now, WINDOW_SECONDS)) >= facts.hourly_limit:
        return Refusal.HOURLY_LIMIT
    return None

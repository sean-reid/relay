"""Task leases with fencing tokens. A stale holder can write files but cannot be accepted.

A task's lease record is kept for the life of the task and never deleted, so its token only
ever grows.
"""

from datetime import datetime, timedelta

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime, require_utc
from relay_domain.results import SubmittedResult

HEARTBEAT_INTERVAL = timedelta(seconds=30)
LEASE_TTL = timedelta(seconds=120)


class Lease(Contract):
    holder: str = Field(min_length=1)
    fencing_token: int = Field(ge=1)
    expires_at: UtcDatetime

    def live(self, now: datetime) -> bool:
        return require_utc(now) < self.expires_at


class LeaseHeldError(Exception):
    pass


class FencedError(Exception):
    pass


def claim(current: Lease | None, holder: str, now: datetime, ttl: timedelta = LEASE_TTL) -> Lease:
    """Take a free or expired lease. Every claim gets a token higher than any before it."""
    if current is not None and current.live(now):
        raise LeaseHeldError(f"held by {current.holder} until {current.expires_at.isoformat()}")
    token = 1 if current is None else current.fencing_token + 1
    return Lease(holder=holder, fencing_token=token, expires_at=require_utc(now) + ttl)


def heartbeat(
    lease: Lease, holder: str, token: int, now: datetime, ttl: timedelta = LEASE_TTL
) -> Lease:
    require_current(lease, holder, token, now)
    return lease.model_copy(update={"expires_at": now + ttl})


def release(lease: Lease, holder: str, token: int, now: datetime) -> Lease:
    """Give the lease up early. The record stays so the next claim takes a higher token."""
    require_current(lease, holder, token, now)
    return lease.model_copy(update={"expires_at": now})


def require_current(lease: Lease | None, holder: str, token: int, now: datetime) -> None:
    """Refuse a holder whose token was superseded or whose lease ran out."""
    if lease is None:
        raise FencedError("no lease exists")
    if token != lease.fencing_token or holder != lease.holder:
        raise FencedError(
            f"{holder} with token {token} was superseded by "
            f"{lease.holder} with token {lease.fencing_token}"
        )
    if not lease.live(now):
        raise FencedError(f"lease expired at {lease.expires_at.isoformat()}")


def require_acceptable(
    lease: Lease | None,
    holder: str,
    token: int,
    now: datetime,
    *,
    expected_revision: str,
    result_revision: str,
) -> None:
    """Gate a result: current holder and token, live lease, and the input revision expected."""
    require_current(lease, holder, token, now)
    if result_revision != expected_revision:
        raise FencedError(
            f"result was produced from {result_revision}, the task expects {expected_revision}"
        )


def require_acceptable_submission(
    lease: Lease | None,
    submitted: SubmittedResult,
    now: datetime,
    *,
    run_id: str,
    task_id: str,
    attempt_id: str,
    expected_revision: str,
) -> None:
    """Gate a submitted result against the task it claims and the lease that task holds now."""
    claimed = (submitted.run_id, submitted.task_id, submitted.attempt_id)
    if claimed != (run_id, task_id, attempt_id):
        raise FencedError(f"result is bound to {claimed}, not {(run_id, task_id, attempt_id)}")
    require_acceptable(
        lease,
        submitted.holder,
        submitted.fencing_token,
        now,
        expected_revision=expected_revision,
        result_revision=submitted.input_revision,
    )

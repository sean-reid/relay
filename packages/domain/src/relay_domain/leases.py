"""Task leases with fencing tokens. A stale holder can write files but cannot be accepted."""

from datetime import datetime, timedelta

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime

HEARTBEAT_INTERVAL = timedelta(seconds=30)
LEASE_TTL = timedelta(seconds=120)


class Lease(Contract):
    holder: str = Field(min_length=1)
    fencing_token: int = Field(ge=1)
    expires_at: UtcDatetime

    def live(self, now: datetime) -> bool:
        return now < self.expires_at


class LeaseHeldError(Exception):
    pass


class FencedError(Exception):
    pass


def claim(current: Lease | None, holder: str, now: datetime, ttl: timedelta = LEASE_TTL) -> Lease:
    """Take a free or expired lease. Every claim gets a token higher than any before it."""
    if current is not None and current.live(now):
        raise LeaseHeldError(f"held by {current.holder} until {current.expires_at.isoformat()}")
    token = 1 if current is None else current.fencing_token + 1
    return Lease(holder=holder, fencing_token=token, expires_at=now + ttl)


def heartbeat(lease: Lease, token: int, now: datetime, ttl: timedelta = LEASE_TTL) -> Lease:
    require_current(lease, token, now)
    return lease.model_copy(update={"expires_at": now + ttl})


def require_current(lease: Lease | None, token: int, now: datetime) -> None:
    """Refuse a holder whose token was superseded or whose lease ran out."""
    if lease is None:
        raise FencedError("no lease exists")
    if token != lease.fencing_token:
        raise FencedError(f"token {token} was superseded by {lease.fencing_token}")
    if not lease.live(now):
        raise FencedError(f"lease expired at {lease.expires_at.isoformat()}")


def require_acceptable(
    lease: Lease | None,
    token: int,
    now: datetime,
    *,
    expected_revision: str,
    result_revision: str,
) -> None:
    """Gate a result: current token, live lease, and the input revision the task expects."""
    require_current(lease, token, now)
    if result_revision != expected_revision:
        raise FencedError(
            f"result was produced from {result_revision}, the task expects {expected_revision}"
        )

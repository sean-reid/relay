"""What both stores decide the same way about the loop lock."""

from datetime import datetime, timedelta

from relay_store.errors import LoopLockHeldError, LoopLockLostError, LoopLockTimeError
from relay_store.loop_lock import CLOCK_SKEW, Held, Holder


def decide(
    stored: Held | None, holder: Holder, at: datetime, ttl: timedelta, renewing: bool
) -> Held:
    """The lock to store after `holder` takes it, or renews it with `renewing`, at `at`.

    A take is refused while another holder's lock has not expired. A renewal is refused when
    the stored lock is not `holder`'s, which an expiry and a takeover bring about; one that
    expired with nobody taking it is still the holder's to renew.
    """
    if ttl <= timedelta(0):
        raise ValueError("the lock's time to live must be more than zero")
    if stored is not None and at < stored.written_at - CLOCK_SKEW:
        raise LoopLockTimeError(
            f"the store lock was written at {stored.written_at.isoformat()}, after {at.isoformat()}"
        )
    mine = stored is not None and stored.holder.id == holder.id
    if renewing and not mine:
        raise LoopLockLostError("the store lock is no longer this loop's")
    if stored is not None and not mine and at < stored.expires_at:
        raise LoopLockHeldError(stored.holder.host, stored.holder.started_at, stored.expires_at)
    return Held(
        schema_version="1.0",
        holder=holder,
        written_at=at,
        expires_at=at + ttl,
        version=0 if stored is None else stored.version + 1,
    )

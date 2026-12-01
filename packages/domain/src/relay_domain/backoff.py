"""How long an infrastructure failure waits before the next try."""

from datetime import timedelta

FIRST_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)


def backoff(retries: int) -> timedelta:
    """The wait after the `retries`th infrastructure failure: 30 seconds, doubling, one hour at most."""
    if retries < 1:
        return timedelta(0)
    return min(FIRST_BACKOFF * (1 << min(retries - 1, 16)), MAX_BACKOFF)

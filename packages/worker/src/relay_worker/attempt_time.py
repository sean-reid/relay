"""How long an attempt may run inside the lease the controller grants it."""

LEASE_MARGIN_SECONDS = 300


def attempt_seconds(lease_seconds: int) -> int:
    """The attempt's time limit: the lease less five minutes, and never under half the lease.

    The margin pays for what the controller does between claiming the lease and accepting the
    result, so an attempt that uses all its time is still inside the lease when it submits.
    """
    return lease_seconds - min(LEASE_MARGIN_SECONDS, lease_seconds // 2)

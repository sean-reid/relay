from datetime import UTC, datetime, timedelta

import pytest

from relay_domain.leases import (
    HEARTBEAT_INTERVAL,
    LEASE_TTL,
    FencedError,
    LeaseHeldError,
    claim,
    heartbeat,
    require_acceptable,
)

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
REVISION = "a" * 64


def test_a_live_lease_cannot_be_taken() -> None:
    lease = claim(None, "worker-a", T0)
    assert lease.fencing_token == 1
    with pytest.raises(LeaseHeldError):
        claim(lease, "worker-b", T0 + timedelta(seconds=119))


def test_heartbeats_keep_a_lease_alive() -> None:
    lease = claim(None, "worker-a", T0)
    now = T0
    for _ in range(10):
        now += HEARTBEAT_INTERVAL
        lease = heartbeat(lease, 1, now)
    assert lease.expires_at == now + LEASE_TTL
    assert lease.fencing_token == 1


def test_a_stale_worker_cannot_be_accepted_after_it_is_fenced() -> None:
    first = claim(None, "worker-a", T0)
    later = T0 + LEASE_TTL
    second = claim(first, "worker-b", later)
    assert second.fencing_token == 2

    with pytest.raises(FencedError, match="superseded"):
        require_acceptable(
            second, first.fencing_token, later, expected_revision=REVISION, result_revision=REVISION
        )
    with pytest.raises(FencedError, match="superseded"):
        heartbeat(second, first.fencing_token, later)
    require_acceptable(
        second, second.fencing_token, later, expected_revision=REVISION, result_revision=REVISION
    )


def test_an_expired_lease_cannot_be_accepted_even_with_the_right_token() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="expired"):
        require_acceptable(
            lease, 1, T0 + LEASE_TTL, expected_revision=REVISION, result_revision=REVISION
        )


def test_a_result_from_another_input_revision_is_refused() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="the task expects"):
        require_acceptable(lease, 1, T0, expected_revision=REVISION, result_revision="b" * 64)

from datetime import UTC, datetime, timedelta

import pytest

from relay_domain.leases import (
    HEARTBEAT_INTERVAL,
    LEASE_TTL,
    FencedError,
    LeaseHeldError,
    claim,
    heartbeat,
    release,
    require_acceptable,
    require_acceptable_submission,
)
from relay_domain.results import SubmittedResult

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
REVISION = "a" * 64


def _accept(
    lease: object, holder: str, token: int, now: datetime, revision: str = REVISION
) -> None:
    require_acceptable(
        lease,  # type: ignore[arg-type]
        holder,
        token,
        now,
        expected_revision=REVISION,
        result_revision=revision,
    )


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
        lease = heartbeat(lease, "worker-a", 1, now)
    assert lease.expires_at == now + LEASE_TTL
    assert lease.fencing_token == 1


def test_a_heartbeat_cannot_revive_an_expired_lease() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="expired"):
        heartbeat(lease, "worker-a", 1, T0 + LEASE_TTL)


def test_a_stale_worker_cannot_be_accepted_after_it_is_fenced() -> None:
    first = claim(None, "worker-a", T0)
    later = T0 + LEASE_TTL
    second = claim(first, "worker-b", later)
    assert second.fencing_token == 2

    with pytest.raises(FencedError, match="superseded"):
        _accept(second, "worker-a", first.fencing_token, later)
    with pytest.raises(FencedError, match="superseded"):
        heartbeat(second, "worker-a", first.fencing_token, later)
    _accept(second, "worker-b", second.fencing_token, later)


def test_the_token_keeps_growing_across_a_release() -> None:
    first = claim(None, "worker-a", T0)
    released = release(first, "worker-a", 1, T0 + timedelta(seconds=10))
    second = claim(released, "worker-a", T0 + timedelta(seconds=10))
    assert second.fencing_token == 2
    with pytest.raises(FencedError, match="superseded"):
        _accept(second, "worker-a", 1, T0 + timedelta(seconds=11))


def test_the_right_token_in_the_wrong_hands_is_refused() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="superseded"):
        _accept(lease, "worker-b", 1, T0)


def test_an_expired_lease_cannot_be_accepted_even_with_the_right_token() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="expired"):
        _accept(lease, "worker-a", 1, T0 + LEASE_TTL)


def test_a_result_from_another_input_revision_is_refused() -> None:
    lease = claim(None, "worker-a", T0)
    with pytest.raises(FencedError, match="the task expects"):
        _accept(lease, "worker-a", 1, T0, revision="b" * 64)


def test_a_naive_clock_is_an_error_not_a_guess() -> None:
    with pytest.raises(ValueError, match="UTC"):
        claim(None, "worker-a", T0.replace(tzinfo=None))


def _submission(**overrides: object) -> SubmittedResult:
    base: dict[str, object] = {
        "run_id": "run-0001",
        "task_id": "lean-proof",
        "attempt_id": "attempt-2",
        "holder": "worker-b",
        "fencing_token": 2,
        "input_revision": REVISION,
        "result": {
            "status": "blocked",
            "summary": "Needs a decision.",
            "candidate_commit": None,
            "artifacts": [],
            "checks_claimed": [],
            "uncertainties": [],
            "proposed_decisions": [],
            "next_context": "",
        },
    }
    return SubmittedResult.model_validate(base | overrides)


def _gate(lease: object, submitted: SubmittedResult, now: datetime) -> None:
    require_acceptable_submission(
        lease,  # type: ignore[arg-type]
        submitted,
        now,
        run_id="run-0001",
        task_id="lean-proof",
        attempt_id="attempt-2",
        expected_revision=REVISION,
    )


def test_a_submission_is_gated_on_everything_it_is_bound_to() -> None:
    later = T0 + LEASE_TTL
    lease = claim(claim(None, "worker-a", T0), "worker-b", later)
    _gate(lease, _submission(), later)
    for change in (
        {"fencing_token": 1},
        {"holder": "worker-a"},
        {"task_id": "documentation"},
        {"attempt_id": "attempt-1"},
        {"run_id": "run-0009"},
        {"input_revision": "b" * 64},
    ):
        with pytest.raises(FencedError):
            _gate(lease, _submission(**change), later)

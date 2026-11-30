from datetime import timedelta

import pytest
from loop_lock_fixture import TTL, at, holder, is_stored, stored_text

from relay_store.errors import LoopLockHeldError, LoopLockLostError, LoopLockTimeError
from relay_store.loop_lock import CLOCK_SKEW, Held, LoopLock, new_holder
from relay_store.records import Records

A, B = holder("a", 10), holder("b", 20)


def test_a_free_lock_is_taken_at_version_zero_and_expires_after_the_ttl(lock: LoopLock) -> None:
    held = lock.take(A, at(100), TTL)
    assert held == Held(
        schema_version="1.0",
        holder=A,
        written_at=at(100),
        expires_at=at(100) + TTL,
        version=0,
    )


def test_a_lock_held_by_another_holder_is_refused_with_who_and_when(lock: LoopLock) -> None:
    lock.take(A, at(100), TTL)
    with pytest.raises(LoopLockHeldError) as refused:
        lock.take(B, at(101), TTL)
    assert (refused.value.host, refused.value.started_at) == ("host-a", at(10))
    assert refused.value.expires_at == at(100) + TTL
    assert str(refused.value) == (
        f"another loop holds the store lock: host-a, started {at(10).isoformat()}, "
        f"expires {(at(100) + TTL).isoformat()}"
    )


def test_a_refusal_changes_nothing(records: Records, lock: LoopLock) -> None:
    lock.take(A, at(100), TTL)
    before = stored_text(records)
    with pytest.raises(LoopLockHeldError):
        lock.take(B, at(101), TTL)
    assert stored_text(records) == before


def test_the_same_holder_takes_its_own_lock_again(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    again = lock.take(A, at(130), TTL)
    assert (again.holder, again.version, again.expires_at) == (A, 1, at(130) + TTL)
    assert first.version == 0


def test_an_expired_lock_is_taken_over_and_the_old_holder_cannot_renew(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    taken = lock.take(B, first.expires_at, TTL)
    assert (taken.holder, taken.version) == (B, 1)
    with pytest.raises(LoopLockHeldError):
        lock.take(A, first.expires_at + timedelta(seconds=1), TTL)
    with pytest.raises(LoopLockLostError):
        lock.renew(first, first.expires_at + timedelta(seconds=1), TTL)


def test_a_holder_that_lost_the_lock_is_told_so_even_when_the_taker_clock_is_ahead(
    lock: LoopLock,
) -> None:
    first = lock.take(A, at(100), TTL)
    ahead = first.expires_at + timedelta(minutes=10)
    lock.take(B, ahead, TTL)
    with pytest.raises(LoopLockLostError):
        lock.renew(first, at(200), TTL)


def test_a_lock_one_second_short_of_expiry_is_still_held(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    with pytest.raises(LoopLockHeldError):
        lock.take(B, first.expires_at - timedelta(seconds=1), TTL)


def test_a_renewal_extends_the_expiry_and_keeps_the_lock_against_others(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    renewed = lock.renew(first, at(200), TTL)
    assert (renewed.holder, renewed.version, renewed.expires_at) == (A, 1, at(200) + TTL)
    with pytest.raises(LoopLockHeldError) as refused:
        lock.take(B, first.expires_at + timedelta(seconds=1), TTL)
    assert refused.value.expires_at == at(200) + TTL


def test_a_lock_that_expired_with_nobody_taking_it_can_still_be_renewed(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    late = first.expires_at + timedelta(minutes=1)
    assert lock.renew(first, late, TTL).expires_at == late + TTL


def test_a_renewal_of_a_released_lock_fails_as_lost(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    lock.release(first)
    with pytest.raises(LoopLockLostError):
        lock.renew(first, at(101), TTL)


def test_a_released_lock_is_taken_at_once_by_another_holder(
    records: Records, lock: LoopLock
) -> None:
    first = lock.take(A, at(100), TTL)
    lock.release(first)
    assert not is_stored(records)
    assert lock.take(B, at(101), TTL).holder == B


def test_releasing_a_lock_another_holder_took_over_changes_nothing(
    records: Records, lock: LoopLock
) -> None:
    first = lock.take(A, at(100), TTL)
    taken = lock.take(B, first.expires_at, TTL)
    before = stored_text(records)
    lock.release(first)
    assert stored_text(records) == before
    with pytest.raises(LoopLockHeldError):
        lock.take(A, first.expires_at + timedelta(seconds=1), TTL)
    assert lock.renew(taken, first.expires_at + timedelta(seconds=2), TTL).holder == B


def test_releasing_a_lock_twice_or_never_taken_is_quiet(lock: LoopLock) -> None:
    first = lock.take(A, at(100), TTL)
    lock.release(first)
    lock.release(first)


def test_another_process_on_the_same_store_sees_the_lock(
    lock: LoopLock, rival_lock: LoopLock
) -> None:
    lock.take(A, at(100), TTL)
    with pytest.raises(LoopLockHeldError):
        rival_lock.take(B, at(101), TTL)
    lock.release(lock.take(A, at(102), TTL))
    assert rival_lock.take(B, at(103), TTL).holder == B


def test_a_call_dated_before_the_last_write_by_more_than_the_bound_is_refused(
    records: Records, lock: LoopLock
) -> None:
    first = lock.take(A, at(1000), TTL)
    before = stored_text(records)
    behind = at(1000) - CLOCK_SKEW - timedelta(seconds=1)
    with pytest.raises(LoopLockTimeError):
        lock.take(B, behind, TTL)
    with pytest.raises(LoopLockTimeError):
        lock.take(A, behind, TTL)
    with pytest.raises(LoopLockTimeError):
        lock.renew(first, behind, TTL)
    assert stored_text(records) == before


def test_a_clock_inside_the_bound_is_refused_as_a_holder_not_as_a_clock(lock: LoopLock) -> None:
    lock.take(A, at(1000), TTL)
    inside = at(1000) - CLOCK_SKEW
    with pytest.raises(LoopLockHeldError):
        lock.take(B, inside, TTL)


def test_a_new_holder_is_a_random_id_on_a_short_host_name_started_when_asked() -> None:
    one, other = new_holder(at(5)), new_holder(at(5))
    assert one.id != other.id
    assert one.started_at == at(5)
    assert "." not in one.host
    assert one.host == other.host


def test_a_ttl_of_nothing_is_refused(lock: LoopLock) -> None:
    with pytest.raises(ValueError, match="more than zero"):
        lock.take(A, at(1), timedelta(0))

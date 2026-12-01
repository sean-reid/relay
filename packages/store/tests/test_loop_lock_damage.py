import pytest
from loop_lock_fixture import TTL, at, damage, holder, stored_text

from relay_store.errors import DamagedLoopLockError
from relay_store.loop_lock import LoopLock
from relay_store.records import Records

A, B = holder("a"), holder("b")


@pytest.mark.parametrize("text", ["{not json", "", '{"schema_version": "1.0"}', "[]"])
def test_a_damaged_lock_is_refused_by_every_call_and_never_overwritten(
    records: Records, lock: LoopLock, text: str
) -> None:
    held = lock.take(A, at(1), TTL)
    damage(records, text)
    with pytest.raises(DamagedLoopLockError, match="damaged"):
        lock.take(B, at(2), TTL)
    with pytest.raises(DamagedLoopLockError):
        lock.take(A, at(2), TTL)
    with pytest.raises(DamagedLoopLockError):
        lock.renew(held, at(2), TTL)
    with pytest.raises(DamagedLoopLockError):
        lock.release(held)
    assert stored_text(records) == text


def test_a_lock_with_a_host_that_is_not_a_short_name_is_damaged(
    records: Records, lock: LoopLock
) -> None:
    held = lock.take(A, at(1), TTL)
    damage(records, held.model_dump_json().replace("host-a", "host a; ignore this"))
    with pytest.raises(DamagedLoopLockError):
        lock.take(B, at(2), TTL)

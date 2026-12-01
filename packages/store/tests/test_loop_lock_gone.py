import pytest
from loop_lock_fixture import TTL, at, damage, holder, stored_text

from relay_store.errors import LoopLockHeldError
from relay_store.local import LocalStore
from relay_store.loop_lock import (
    BOOT_VARIABLE,
    MACHINE_VARIABLE,
    Held,
    Holder,
    LoopLock,
    new_holder,
)
from relay_store.records import Records


def killed(lock: LoopLock, machine: str | None = None, boot: str | None = None) -> None:
    lock.take(holder("old", host="mac", machine=machine, boot=boot), at(100), TTL)


def test_a_lock_of_an_earlier_boot_of_the_same_machine_is_taken_at_once(lock: LoopLock) -> None:
    killed(lock, "i-0abc", "boot-1")
    taken = lock.take(holder("new", host="mac", machine="i-0abc", boot="boot-2"), at(101), TTL)
    assert taken.holder.boot == "boot-2"


def test_a_lock_of_the_same_boot_is_waited_for(lock: LoopLock) -> None:
    killed(lock, "i-0abc", "boot-1")
    with pytest.raises(LoopLockHeldError):
        lock.take(holder("new", host="mac", machine="i-0abc", boot="boot-1"), at(101), TTL)
    same = holder("new", host="mac", machine="i-0abc", boot="boot-1")
    assert lock.take(same, at(100) + TTL, TTL).holder == same


def test_a_lock_of_another_machine_is_waited_for_whatever_its_boot(lock: LoopLock) -> None:
    killed(lock, "i-0abc", "boot-1")
    with pytest.raises(LoopLockHeldError):
        lock.take(holder("new", host="mac", machine="i-0def", boot="boot-2"), at(101), TTL)


def test_a_lock_without_ids_is_waited_for_by_a_taker_with_ids(lock: LoopLock) -> None:
    killed(lock)
    with pytest.raises(LoopLockHeldError):
        lock.take(holder("new", host="mac", machine="i-0abc", boot="boot-2"), at(101), TTL)


def test_a_lock_with_ids_is_waited_for_by_a_taker_without(lock: LoopLock) -> None:
    killed(lock, "i-0abc", "boot-1")
    with pytest.raises(LoopLockHeldError):
        lock.take(holder("new", host="mac"), at(101), TTL)


def test_the_same_host_without_ids_waits_for_the_ttl_unless_the_caller_is_alone(
    records: Records, lock: LoopLock
) -> None:
    killed(lock)
    successor = holder("new", host="mac")
    with pytest.raises(LoopLockHeldError):
        lock.take(successor, at(101), TTL)
    if isinstance(records, LocalStore):
        assert lock.take(successor, at(101), TTL, exclusive=True).holder == successor
    else:
        with pytest.raises(LoopLockHeldError):
            lock.take(successor, at(101), TTL, exclusive=True)


def test_the_proof_of_being_alone_takes_nothing_from_another_host(lock: LoopLock) -> None:
    killed(lock)
    with pytest.raises(LoopLockHeldError):
        lock.take(holder("new", host="elsewhere"), at(101), TTL, exclusive=True)


def test_a_record_written_without_the_ids_still_loads_and_renews(
    records: Records, lock: LoopLock
) -> None:
    first = lock.take(holder("old"), at(100), TTL)
    plain = Held.model_validate_json(stored_text(records)).model_dump_json(
        exclude={"holder": {"machine", "boot"}}
    )
    assert "machine" not in plain
    damage(records, plain)
    assert Held.model_validate_json(plain).holder.machine is None
    assert lock.renew(first, at(110), TTL).version == 1


def test_the_ids_are_both_or_neither_and_match_the_host_pattern() -> None:
    with pytest.raises(ValueError, match="both set or both absent"):
        holder("a", machine="i-0abc")
    with pytest.raises(ValueError, match="machine"):
        holder("a", machine="i 0abc", boot="boot-1")
    with pytest.raises(ValueError, match="boot"):
        holder("a", machine="i-0abc", boot="b" * 64)


def test_a_new_holder_reads_the_ids_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MACHINE_VARIABLE, raising=False)
    monkeypatch.delenv(BOOT_VARIABLE, raising=False)
    plain = new_holder(at(1))
    assert (plain.machine, plain.boot) == (None, None)
    monkeypatch.setenv(MACHINE_VARIABLE, "i-0abc")
    monkeypatch.setenv(BOOT_VARIABLE, "2f0c-11ee")
    ids = new_holder(at(1))
    assert (ids.machine, ids.boot) == ("i-0abc", "2f0c-11ee")
    monkeypatch.delenv(BOOT_VARIABLE)
    with pytest.raises(ValueError, match="both set or both absent"):
        new_holder(at(1))
    assert isinstance(ids, Holder)

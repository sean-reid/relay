from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from botocore.exceptions import ConnectionClosedError
from loop_lock_fixture import TTL, at, holder
from outbox_fixture import race
from reply_fixture import LosesTheReply

from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_loop_lock import DynamoLoopLock
from relay_store.errors import LoopLockHeldError, LoopLockLostError, StoreUnavailableError
from relay_store.loop_lock import LoopLock

A, B = holder("a"), holder("b")


def losing(dynamo: DynamoRecords, dynamodb: Any) -> DynamoLoopLock:
    return DynamoLoopLock(DynamoRecords(dynamo.table_name, LosesTheReply(dynamodb)))  # type: ignore[arg-type]


def attempt(lock: LoopLock, who: Any) -> str:
    try:
        lock.take(who, at(100), TTL)
    except LoopLockHeldError:
        return "refused"
    return "taken"


def test_two_takers_at_once_one_wins_and_the_other_is_refused(
    lock: LoopLock, rival_lock: LoopLock
) -> None:
    results = race([partial(attempt, lock, A), partial(attempt, rival_lock, B)])
    assert sorted(results) == ["refused", "taken"]


def test_eight_takers_at_once_one_wins(lock: LoopLock, rival_lock: LoopLock) -> None:
    writers = (lock, rival_lock)
    who = [holder(f"t{i}") for i in range(8)]
    results = race([partial(attempt, writers[i % 2], who[i]) for i in range(8)])
    assert sorted(results) == ["refused"] * 7 + ["taken"]


def test_two_takers_of_an_expired_lock_at_once_one_wins(
    lock: LoopLock, rival_lock: LoopLock
) -> None:
    first = lock.take(holder("old"), at(0), TTL)
    late = first.expires_at + timedelta(seconds=1)

    def take(writer: LoopLock, who: Any) -> str:
        try:
            writer.take(who, late, TTL)
        except LoopLockHeldError:
            return "refused"
        return "taken"

    results = race([partial(take, lock, A), partial(take, rival_lock, B)])
    assert sorted(results) == ["refused", "taken"]
    with pytest.raises(LoopLockLostError):
        lock.renew(first, late, TTL)


def test_a_take_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    held = losing(dynamo, dynamodb).take(A, at(1), TTL)
    assert held.version == 0
    plain = DynamoLoopLock(dynamo)
    assert plain.renew(held, at(2), TTL).version == 1
    with pytest.raises(LoopLockHeldError):
        plain.take(B, at(3), TTL)


def test_a_renewal_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLoopLock(dynamo)
    first = plain.take(A, at(1), TTL)
    renewed = losing(dynamo, dynamodb).renew(first, at(2), TTL)
    assert (renewed.version, renewed.expires_at) == (1, at(2) + TTL)
    assert plain.renew(renewed, at(3), TTL).version == 2


def test_the_next_holder_of_an_expired_lock_is_stored_once_when_the_reply_is_lost(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLoopLock(dynamo)
    first = plain.take(A, at(1), TTL)
    taken = losing(dynamo, dynamodb).take(B, first.expires_at, TTL)
    assert (taken.holder, taken.version) == (B, 1)
    with pytest.raises(LoopLockLostError):
        plain.renew(first, first.expires_at, TTL)


def test_a_release_whose_reply_was_lost_is_quiet_and_frees_the_lock(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLoopLock(dynamo)
    first = plain.take(A, at(1), TTL)
    losing(dynamo, dynamodb).release(first)
    assert plain.take(B, at(2), TTL).version == 0


class NeverReplies(LosesTheReply):
    def transact_write_items(self, **request: Any) -> Any:
        raise ConnectionClosedError(endpoint_url="http://localhost:8000")


def test_a_take_that_cannot_be_confirmed_says_so_and_is_not_stored(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    never = DynamoLoopLock(
        DynamoRecords(dynamo.table_name, NeverReplies(dynamodb), deadline_seconds=0.0)  # type: ignore[arg-type]
    )
    with pytest.raises(StoreUnavailableError):
        never.take(A, at(1), TTL)
    assert DynamoLoopLock(dynamo).take(B, at(2), TTL).version == 0


class Interleaves:
    """A client that runs `between` once, just before its first transaction."""

    def __init__(self, client: Any, between: Callable[[], None]) -> None:
        self.client = client
        self.between: Callable[[], None] | None = between

    def transact_write_items(self, **request: Any) -> Any:
        if self.between is not None:
            between, self.between = self.between, None
            between()
        return self.client.transact_write_items(**request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


def test_a_taker_that_read_an_expired_lock_is_refused_when_it_was_released_and_taken_again(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLoopLock(dynamo)
    first = plain.take(A, at(0), TTL)
    late = first.expires_at + timedelta(seconds=1)
    third = holder("c")

    def release_then_take() -> None:
        plain.release(first)
        assert plain.take(third, late + timedelta(seconds=1), TTL).version == 0

    slow = DynamoLoopLock(
        DynamoRecords(dynamo.table_name, Interleaves(dynamodb, release_then_take))
    )  # type: ignore[arg-type]
    with pytest.raises(LoopLockHeldError) as refused:
        slow.take(B, late, TTL)
    assert refused.value.host == third.host
    with pytest.raises(LoopLockLostError):
        plain.renew(first.model_copy(update={"holder": B}), late, TTL)

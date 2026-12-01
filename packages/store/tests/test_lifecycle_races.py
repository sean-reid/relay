from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from botocore.exceptions import ConnectionClosedError
from lifecycle_fixture import Counting, alert_of, at, beat_of, sleep_of
from outbox_fixture import race
from reply_fixture import LosesTheReply

from relay_domain.lifecycle import LifecycleRecord
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import LifecycleRaceError, StoreUnavailableError
from relay_store.lifecycle import BEAT_TRIES, LifecycleRecords


def losing(dynamo: DynamoRecords, dynamodb: Any) -> DynamoLifecycle:
    return DynamoLifecycle(DynamoRecords(dynamo.table_name, LosesTheReply(dynamodb)))  # type: ignore[arg-type]


def test_a_beat_and_an_alert_at_once_both_land(
    lifecycle: LifecycleRecords, rival_lifecycle: LifecycleRecords
) -> None:
    lifecycle.sleep(sleep_of(10), at(10))
    rival_lifecycle.read()
    race([partial(lifecycle.beat, beat_of(20)), partial(rival_lifecycle.alerted, alert_of(21))])
    stored = lifecycle.read()
    assert stored is not None
    assert (stored.sleep, stored.beat, stored.alert) == (sleep_of(10), beat_of(20), alert_of(21))
    assert stored.version == 2


def test_every_part_written_by_eight_writers_at_once_is_kept(
    lifecycle: LifecycleRecords, rival_lifecycle: LifecycleRecords
) -> None:
    lifecycle.beat(beat_of(10))
    rival_lifecycle.read()
    writers = (lifecycle, rival_lifecycle)
    actions: list[Callable[[], LifecycleRecord]] = []
    for i in range(4):
        actions.append(partial(writers[i % 2].alerted, alert_of(20 + i, f"key-{i}")))
        actions.append(partial(writers[(i + 1) % 2].sleep, sleep_of(30 + i), at(30 + i)))
    race(actions)
    stored = lifecycle.read()
    assert stored is not None
    assert stored.beat == beat_of(10)
    assert stored.sleep is not None
    assert stored.alert is not None
    assert stored.version == 8


def test_a_sleep_and_a_wake_by_different_writers_leave_a_consistent_record(
    lifecycle: LifecycleRecords, rival_lifecycle: LifecycleRecords
) -> None:
    lifecycle.beat(beat_of(10))
    rival_lifecycle.read()
    race([partial(lifecycle.sleep, sleep_of(20), at(20)), partial(rival_lifecycle.quiet, at(21))])
    stored = lifecycle.read()
    assert stored is not None
    assert (stored.sleep, stored.beat, stored.alert) == (sleep_of(20), beat_of(10), None)


@pytest.mark.parametrize("write", ["sleep", "woke", "beat", "alerted", "quiet"])
def test_a_write_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any, write: str
) -> None:
    plain = DynamoLifecycle(dynamo)
    plain.sleep(sleep_of(10), at(10))
    calls = {
        "sleep": lambda store: store.sleep(sleep_of(20), at(20)),
        "woke": lambda store: store.woke(at(20)),
        "beat": lambda store: store.beat(beat_of(20)),
        "alerted": lambda store: store.alerted(alert_of(20)),
        "quiet": lambda store: store.quiet(at(20)),
    }
    done = calls[write](losing(dynamo, dynamodb))
    assert done.version == 1
    assert plain.read() == done
    assert plain.beat(beat_of(30)).version == 2


def test_the_first_write_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    done = losing(dynamo, dynamodb).sleep(sleep_of(10), at(10))
    assert done.version == 0
    assert DynamoLifecycle(dynamo).beat(beat_of(20)).version == 1


def test_a_warm_beat_whose_reply_was_lost_is_settled_by_the_token(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    store = losing(dynamo, dynamodb)
    store.sleep(sleep_of(10), at(10))
    store._db.client.lost = False  # type: ignore[attr-defined]
    beaten = store.beat(beat_of(70))
    assert beaten.version == 1
    assert DynamoLifecycle(dynamo).read() == beaten


class NeverReplies(LosesTheReply):
    def transact_write_items(self, **request: Any) -> Any:
        raise ConnectionClosedError(endpoint_url="http://localhost:8000")


def test_a_write_that_cannot_be_confirmed_says_so_and_is_not_stored(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    never = DynamoLifecycle(
        DynamoRecords(dynamo.table_name, NeverReplies(dynamodb), deadline_seconds=0.0)  # type: ignore[arg-type]
    )
    with pytest.raises(StoreUnavailableError):
        never.sleep(sleep_of(10), at(10))
    assert DynamoLifecycle(dynamo).read() is None


def test_a_beat_after_a_write_costs_one_transaction_and_no_read(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    counted = Counting(dynamodb)
    store = DynamoLifecycle(DynamoRecords(dynamo.table_name, counted))  # type: ignore[arg-type]
    store.sleep(sleep_of(10), at(10))
    counted.calls.clear()
    for i in range(5):
        store.beat(beat_of(70 + 60 * i))
    assert counted.calls == {"transact_write_items": 5}


def test_a_beat_after_a_read_costs_one_transaction_and_no_read(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    DynamoLifecycle(dynamo).sleep(sleep_of(10), at(10))
    counted = Counting(dynamodb)
    store = DynamoLifecycle(DynamoRecords(dynamo.table_name, counted))  # type: ignore[arg-type]
    store.read()
    counted.calls.clear()
    store.beat(beat_of(70))
    assert counted.calls == {"transact_write_items": 1}


def test_a_beat_that_lost_a_race_reads_once_and_tries_again(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    counted = Counting(dynamodb)
    store = DynamoLifecycle(DynamoRecords(dynamo.table_name, counted))  # type: ignore[arg-type]
    store.beat(beat_of(10))
    DynamoLifecycle(dynamo).alerted(alert_of(20))
    counted.calls.clear()
    beaten = store.beat(beat_of(70))
    assert counted.calls == {"transact_write_items": 2, "get_item": 1}
    assert beaten.alert == alert_of(20)


class Interleaves:
    """A client that runs `between` before every transaction."""

    def __init__(self, client: Any, between: Callable[[], None]) -> None:
        self.client = client
        self.between = between
        self.transactions = 0

    def transact_write_items(self, **request: Any) -> Any:
        self.transactions += 1
        self.between()
        return self.client.transact_write_items(**request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


def test_a_beat_that_keeps_losing_gives_up_with_its_own_error_and_writes_nothing(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLifecycle(dynamo)
    plain.alerted(alert_of(1))
    turns = iter(range(100))

    def other_writer() -> None:
        plain.alerted(alert_of(2 + next(turns), "other"))

    client = Interleaves(dynamodb, other_writer)
    store = DynamoLifecycle(DynamoRecords(dynamo.table_name, client))  # type: ignore[arg-type]
    store.read()
    with pytest.raises(LifecycleRaceError):
        store.beat(beat_of(500))
    assert client.transactions == BEAT_TRIES
    assert plain.read().beat is None  # type: ignore[union-attr]


def test_the_error_a_beat_gives_up_with_is_not_a_store_outage() -> None:
    assert not issubclass(LifecycleRaceError, StoreUnavailableError)


def test_a_beat_from_a_second_thread_and_a_sleep_on_one_instance_both_land(
    lifecycle: LifecycleRecords,
) -> None:
    lifecycle.alerted(alert_of(1))
    race([partial(lifecycle.beat, beat_of(20)), partial(lifecycle.sleep, sleep_of(21), at(21))])
    stored = lifecycle.read()
    assert stored is not None
    assert (stored.beat, stored.sleep, stored.alert) == (beat_of(20), sleep_of(21), alert_of(1))
    assert stored.version == 2


def test_a_cache_whose_item_was_deleted_is_written_over_without_losing_the_write(
    dynamo: DynamoRecords,
) -> None:
    store = DynamoLifecycle(dynamo)
    store.alerted(alert_of(10))
    dynamo.client.delete_item(
        TableName=dynamo.table_name, Key={"pk": {"S": "LIFECYCLE"}, "sk": {"S": "LIFECYCLE"}}
    )
    beaten = store.beat(beat_of(70))
    assert (beaten.version, beaten.alert) == (0, None)
    assert DynamoLifecycle(dynamo).read() == beaten


def test_a_cache_whose_item_was_replaced_by_another_instance_keeps_the_new_parts(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    store = DynamoLifecycle(dynamo)
    store.beat(beat_of(10))
    dynamo.client.delete_item(
        TableName=dynamo.table_name, Key={"pk": {"S": "LIFECYCLE"}, "sk": {"S": "LIFECYCLE"}}
    )
    other = DynamoLifecycle(DynamoRecords(dynamo.table_name, dynamodb))
    other.sleep(sleep_of(20), at(20))
    beaten = store.beat(beat_of(70))
    assert (beaten.sleep, beaten.beat, beaten.version) == (sleep_of(20), beat_of(70), 1)


class LosesTheReplyThenAnotherWrites(LosesTheReply):
    """The first transaction lands, another writer writes, and then the reply is lost."""

    def __init__(self, client: Any, between: Callable[[], object]) -> None:
        super().__init__(client)
        self.between = between

    def transact_write_items(self, **request: Any) -> Any:
        done = self.client.transact_write_items(**request)
        if not self.lost:
            self.lost = True
            self.between()
            raise ConnectionClosedError(endpoint_url="http://localhost:8000")
        return done


def test_a_lost_reply_followed_by_another_writers_write_loses_neither(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoLifecycle(dynamo)
    plain.sleep(sleep_of(10), at(10))
    client = LosesTheReplyThenAnotherWrites(dynamodb, lambda: plain.alerted(alert_of(30)))
    store = DynamoLifecycle(DynamoRecords(dynamo.table_name, client))  # type: ignore[arg-type]
    beaten = store.beat(beat_of(20))
    stored = plain.read()
    assert stored is not None
    assert stored == beaten
    assert (stored.sleep, stored.beat, stored.alert) == (sleep_of(10), beat_of(20), alert_of(30))

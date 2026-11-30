from functools import partial
from typing import Any

import pytest
from botocore.exceptions import ConnectionClosedError
from outbox_fixture import BROKE, KEY, KIND, SENT, at, race
from reply_fixture import LosesTheReply

from relay_domain.outbox import DeliveryState
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.errors import StoreUnavailableError
from relay_store.outbox import OutboxRecords


def losing(dynamo: DynamoRecords, dynamodb: Any) -> DynamoOutbox:
    return DynamoOutbox(DynamoRecords(dynamo.table_name, LosesTheReply(dynamodb)))  # type: ignore[arg-type]


def test_two_failures_at_once_each_count_one_try_and_bump_the_version_once(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    results = race(
        [
            lambda: outbox.record(KEY, KIND, BROKE, at(1)),
            lambda: rival_outbox.record(KEY, KIND, BROKE, at(2)),
        ]
    )
    assert sorted(item.version for item in results) == [0, 1]
    stored = outbox.get(KEY)
    assert stored is not None
    assert (stored.tries, stored.version) == (2, 1)
    assert stored in results


def test_six_failures_at_once_lose_no_update(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    writers = (outbox, rival_outbox)
    results = race([partial(writers[i % 2].record, KEY, KIND, BROKE, at(i)) for i in range(6)])
    assert sorted(item.version for item in results) == [0, 1, 2, 3, 4, 5]
    stored = outbox.get(KEY)
    assert stored is not None
    assert (stored.tries, stored.version) == (6, 5)


def test_a_send_and_a_failure_at_once_end_as_one_of_the_two_orders(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    results = race(
        [
            lambda: outbox.record(KEY, KIND, SENT, at(1)),
            lambda: rival_outbox.record(KEY, KIND, BROKE, at(2)),
        ]
    )
    stored = outbox.get(KEY)
    assert stored is not None
    assert stored in results
    shapes = sorted((r.state.value, r.tries, r.version) for r in results)
    if stored.tries == 1:
        assert shapes == [("sent", 1, 0), ("sent", 1, 0)]
    else:
        assert shapes == [("failed", 1, 0), ("sent", 2, 1)]
        assert (stored.state, stored.tries, stored.version) == (DeliveryState.SENT, 2, 1)
    assert outbox.record(KEY, KIND, SENT, at(3)) == stored


def test_the_cutover_set_by_eight_writers_at_once_is_one_value_they_all_return(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    writers = (outbox, rival_outbox)
    results = race([partial(writers[i % 2].set_cutover, at(i)) for i in range(8)])
    assert len(set(results)) == 1
    assert outbox.cutover() == results[0]
    assert results[0] in {at(i) for i in range(8)}


def test_a_failure_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    recorded = losing(dynamo, dynamodb).record(KEY, KIND, BROKE, at(1))
    assert (recorded.tries, recorded.version) == (1, 0)
    plain = DynamoOutbox(dynamo)
    assert plain.get(KEY) == recorded
    assert plain.record(KEY, KIND, BROKE, at(2)).version == 1


def test_a_cutover_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    assert losing(dynamo, dynamodb).set_cutover(at(1)) == at(1)
    plain = DynamoOutbox(dynamo)
    assert plain.cutover() == at(1)
    assert plain.set_cutover(at(2)) == at(1)


def test_a_change_on_top_of_a_stored_delivery_whose_reply_was_lost_counts_once(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    plain = DynamoOutbox(dynamo)
    plain.record(KEY, KIND, BROKE, at(1))
    recorded = losing(dynamo, dynamodb).record(KEY, KIND, SENT, at(2))
    assert (recorded.state, recorded.version, recorded.tries) == (DeliveryState.SENT, 1, 2)
    assert plain.get(KEY) == recorded


class NeverReplies(LosesTheReply):
    def transact_write_items(self, **request: Any) -> Any:
        raise ConnectionClosedError(endpoint_url="http://localhost:8000")


def never(dynamo: DynamoRecords, dynamodb: Any) -> DynamoOutbox:
    client = NeverReplies(dynamodb)
    return DynamoOutbox(DynamoRecords(dynamo.table_name, client, deadline_seconds=0.0))  # type: ignore[arg-type]


def test_a_delivery_that_cannot_be_confirmed_says_so_and_is_not_stored(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    with pytest.raises(StoreUnavailableError):
        never(dynamo, dynamodb).record(KEY, KIND, SENT, at(1))
    assert DynamoOutbox(dynamo).get(KEY) is None


def test_a_cutover_that_cannot_be_confirmed_says_so_and_is_not_stored(
    dynamo: DynamoRecords, dynamodb: Any
) -> None:
    with pytest.raises(StoreUnavailableError):
        never(dynamo, dynamodb).set_cutover(at(1))
    assert DynamoOutbox(dynamo).cutover() is None

from datetime import timedelta

import pytest
from outbox_fixture import BROKE, KEY, KIND, SENT, at

from relay_domain.outbox import Delivery, DeliveryState, Failed
from relay_store.outbox import OutboxRecords
from relay_store.outbox_rules import GIVE_UP_AFTER


def test_a_key_nobody_recorded_has_no_delivery(outbox: OutboxRecords) -> None:
    assert outbox.get(KEY) is None
    assert outbox.known([KEY]) == {}


def test_a_sent_delivery_is_stored_at_version_zero_and_read_back_equal(
    outbox: OutboxRecords,
) -> None:
    recorded = outbox.record(KEY, KIND, SENT, at(1))
    assert recorded == Delivery(
        schema_version="1.0",
        key=KEY,
        kind=KIND,
        first_tried_at=at(1),
        last_tried_at=at(1),
        tries=1,
        state=DeliveryState.SENT,
        sent_at=at(1),
        version=0,
    )
    assert outbox.get(KEY) == recorded


def test_recording_a_sent_delivery_again_changes_nothing(outbox: OutboxRecords) -> None:
    first = outbox.record(KEY, KIND, SENT, at(1))
    assert outbox.record(KEY, KIND, SENT, at(2)) == first
    assert outbox.record(KEY, KIND, BROKE, at(3)) == first
    assert outbox.get(KEY) == first


def test_each_failure_counts_a_try_and_a_version(outbox: OutboxRecords) -> None:
    one = outbox.record(KEY, KIND, Failed("ConnectError"), at(1))
    two = outbox.record(KEY, KIND, Failed("TimeoutError"), at(31))
    assert (one.tries, one.version, one.error) == (1, 0, "ConnectError")
    assert (two.tries, two.version, two.error) == (2, 1, "TimeoutError")
    assert (two.first_tried_at, two.last_tried_at) == (at(1), at(31))
    assert outbox.get(KEY) == two


def test_a_send_after_failures_is_stored_as_sent(outbox: OutboxRecords) -> None:
    outbox.record(KEY, KIND, BROKE, at(1))
    sent = outbox.record(KEY, KIND, SENT, at(5))
    assert (sent.state, sent.tries, sent.version, sent.error) == (DeliveryState.SENT, 2, 1, None)
    assert outbox.get(KEY) == sent


def test_a_failure_past_a_day_gives_up_and_that_stays(outbox: OutboxRecords) -> None:
    outbox.record(KEY, KIND, BROKE, at(0))
    on_the_day = outbox.record(KEY, KIND, BROKE, at(0) + GIVE_UP_AFTER)
    assert on_the_day.state is DeliveryState.FAILED
    gave_up = outbox.record(KEY, KIND, BROKE, at(0) + GIVE_UP_AFTER + timedelta(seconds=1))
    assert (gave_up.state, gave_up.tries, gave_up.version) == (DeliveryState.GIVEN_UP, 3, 2)
    assert outbox.record(KEY, KIND, SENT, at(3000)) == gave_up
    assert outbox.record(KEY, KIND, BROKE, at(4000)) == gave_up
    assert outbox.get(KEY) == gave_up


def test_another_writer_on_the_same_store_sees_what_was_recorded(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    recorded = outbox.record(KEY, KIND, BROKE, at(1))
    assert rival_outbox.get(KEY) == recorded
    assert rival_outbox.record(KEY, KIND, SENT, at(2)).version == 1
    assert outbox.get(KEY) is not None
    assert outbox.record(KEY, KIND, BROKE, at(3)).state is DeliveryState.SENT


def test_deliveries_of_different_keys_are_kept_apart(outbox: OutboxRecords) -> None:
    other = "month/2026-11"
    assert outbox.get(other) is None
    sent = outbox.record(KEY, KIND, SENT, at(1))
    assert outbox.get(other) is None
    failed = outbox.record(other, "month_limit", BROKE, at(2))
    assert (outbox.get(KEY), outbox.get(other)) == (sent, failed)
    assert outbox.known([KEY, other]) == {KEY: sent, other: failed}


def test_known_returns_the_deliveries_of_a_batch_of_150_keys_and_skips_the_rest(
    outbox: OutboxRecords,
) -> None:
    keys = [f"step/0194f5a0-0000-7000-8000-000000000001/{number}" for number in range(300)]
    stored = {key: outbox.record(key, "loop_trouble", SENT, at(1)) for key in keys[:150]}
    found = outbox.known([*keys, keys[0], keys[1]])
    assert found == stored
    assert outbox.known([]) == {}
    assert outbox.known(keys[150:]) == {}


def test_a_batch_of_exactly_one_page_and_one_over_are_read_whole(outbox: OutboxRecords) -> None:
    keys = [f"step/0194f5a0-0000-7000-8000-000000000002/{number}" for number in range(101)]
    for key in keys:
        outbox.record(key, "loop_trouble", SENT, at(1))
    assert set(outbox.known(keys[:100])) == set(keys[:100])
    assert set(outbox.known(keys)) == set(keys)


@pytest.mark.parametrize("key", ["", "run", "run/", "Run/abc", "run/a b", "run/../x", "run/a_b"])
def test_a_key_that_is_not_a_prefix_and_ids_is_refused_by_every_call(
    outbox: OutboxRecords, key: str
) -> None:
    with pytest.raises(ValueError, match="key"):
        outbox.get(key)
    with pytest.raises(ValueError, match="key"):
        outbox.known([KEY, key])
    with pytest.raises(ValueError, match="key"):
        outbox.record(key, KIND, SENT, at(1))


def test_the_cutover_is_none_until_it_is_set_and_the_first_call_sets_it(
    outbox: OutboxRecords, rival_outbox: OutboxRecords
) -> None:
    assert outbox.cutover() is None
    assert outbox.set_cutover(at(5)) == at(5)
    assert outbox.set_cutover(at(9)) == at(5)
    assert rival_outbox.set_cutover(at(1)) == at(5)
    assert outbox.cutover() == at(5)
    assert rival_outbox.cutover() == at(5)


def test_the_cutover_does_not_appear_as_a_delivery(outbox: OutboxRecords) -> None:
    outbox.set_cutover(at(5))
    assert outbox.get(KEY) is None
    assert outbox.known([KEY]) == {}
    assert outbox.record(KEY, KIND, SENT, at(6)).version == 0
    assert outbox.cutover() == at(5)

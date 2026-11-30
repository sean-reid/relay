from datetime import timedelta

from outbox_fixture import BROKE, KEY, KIND, SENT, at

from relay_domain.outbox import Delivery, DeliveryState, Failed
from relay_store.outbox_rules import GIVE_UP_AFTER, decide

DAY = GIVE_UP_AFTER


def failed(minutes: float = 0) -> Delivery:
    return decide(KEY, KIND, None, BROKE, at(minutes)).delivery


def test_a_first_send_is_a_sent_delivery_at_version_zero() -> None:
    decided = decide(KEY, KIND, None, SENT, at(5))
    assert decided.changed
    assert decided.delivery == Delivery(
        schema_version="1.0",
        key=KEY,
        kind=KIND,
        first_tried_at=at(5),
        last_tried_at=at(5),
        tries=1,
        state=DeliveryState.SENT,
        sent_at=at(5),
        version=0,
    )


def test_a_first_failure_is_a_failed_delivery_that_names_the_error_type() -> None:
    decided = decide(KEY, KIND, None, Failed("ConnectError"), at(5))
    assert decided.changed
    held = decided.delivery
    assert (held.state, held.error, held.tries, held.version) == (
        DeliveryState.FAILED,
        "ConnectError",
        1,
        0,
    )
    assert held.sent_at is None


def test_a_failure_after_a_failure_counts_the_try_and_moves_the_last_try() -> None:
    first = failed(0)
    again = decide(KEY, KIND, first, Failed("TimeoutError"), at(30)).delivery
    assert (again.tries, again.version, again.state) == (2, 1, DeliveryState.FAILED)
    assert (again.first_tried_at, again.last_tried_at) == (at(0), at(30))
    assert again.error == "TimeoutError"


def test_a_send_after_failures_is_sent_and_counts_the_try() -> None:
    sent = decide(KEY, KIND, failed(0), SENT, at(10)).delivery
    assert (sent.state, sent.tries, sent.version, sent.error) == (DeliveryState.SENT, 2, 1, None)
    assert (sent.first_tried_at, sent.sent_at) == (at(0), at(10))


def test_a_sent_delivery_is_final() -> None:
    sent = decide(KEY, KIND, None, SENT, at(0)).delivery
    for outcome in (SENT, BROKE):
        decided = decide(KEY, KIND, sent, outcome, at(5))
        assert (decided.changed, decided.delivery) == (False, sent)


def test_a_day_of_failures_gives_up_only_past_the_day() -> None:
    first = failed(0)
    on_the_day = decide(KEY, KIND, first, BROKE, at(0) + DAY).delivery
    assert on_the_day.state is DeliveryState.FAILED
    past = decide(KEY, KIND, first, BROKE, at(0) + DAY + timedelta(seconds=1)).delivery
    assert (past.state, past.tries, past.error) == (DeliveryState.GIVEN_UP, 2, "ChannelError")


def test_a_given_up_delivery_is_final_even_for_a_send() -> None:
    given_up = decide(KEY, KIND, failed(0), BROKE, at(0) + DAY + timedelta(minutes=1)).delivery
    for outcome in (SENT, BROKE):
        decided = decide(KEY, KIND, given_up, outcome, at(3000))
        assert (decided.changed, decided.delivery) == (False, given_up)


def test_a_send_that_comes_after_a_day_of_failures_is_still_sent() -> None:
    sent = decide(KEY, KIND, failed(0), SENT, at(0) + DAY + timedelta(hours=1)).delivery
    assert sent.state is DeliveryState.SENT


def test_the_kind_and_first_try_are_the_first_ones_and_the_last_try_never_goes_back() -> None:
    first = failed(10)
    again = decide(KEY, "month_limit", first, BROKE, at(5)).delivery
    assert (again.kind, again.first_tried_at, again.last_tried_at) == (KIND, at(10), at(10))

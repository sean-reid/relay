"""The loop sending through a channel that fails, refuses, raises, or meets a damaged outbox."""

import hashlib
from datetime import datetime, timedelta
from typing import Any

import pytest
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import GOOD, OWNER
from telling_support import about, asking, keys, kinds, start, waiting

from relay_controller.channels import ChannelError
from relay_controller.messages import Kind, Message
from relay_controller.sending import REFUSED_REASON
from relay_domain.outbox import DeliveryState
from relay_domain.states import RunState
from relay_store.errors import StoreUnavailableError


class Timed(RecordingChannel):
    """Notes the loop's clock at each attempt, whether it succeeds or not."""

    def __init__(self, shop: Shop, failures: list[ChannelError] | None = None) -> None:
        super().__init__(failures)
        self.shop = shop
        self.tries: list[datetime] = []

    def send(self, message: Message) -> None:
        self.tries.append(self.shop.wall())
        super().send(message)


def gaps(channel: Timed) -> list[float]:
    return [(b - a).total_seconds() for a, b in zip(channel.tries, channel.tries[1:], strict=False)]


def ask_one(shop: Shop, channel: RecordingChannel, name: str = "asks") -> str:
    asking(shop)
    start(shop, channel)
    run = shop.submit(name, at=shop.wall())
    shop.until(lambda: waiting(shop, run))
    return run


def question_key(shop: Shop, run: str) -> str:
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    return f"question/{run}/{question.attempt_id}"


def test_a_failure_that_may_pass_is_recorded_not_retried_early_and_sent_later(shop: Shop) -> None:
    channel = Timed(shop, [ChannelError("down")])
    run = ask_one(shop, channel)
    shop.loop(channel=channel)
    delivery = shop.backend.outbox.get(question_key(shop, run))
    assert delivery is not None
    assert (delivery.state, delivery.error) == (DeliveryState.FAILED, "ChannelError")

    shop.cycles(12, channel=channel)
    assert len(channel.tries) == 2
    assert gaps(channel)[0] >= 60
    assert kinds(channel) == [Kind.QUESTION]
    delivery = shop.backend.outbox.get(question_key(shop, run))
    assert delivery is not None
    assert (delivery.state, delivery.tries) == (DeliveryState.SENT, 2)


def test_a_wait_the_service_asked_for_is_honoured(shop: Shop) -> None:
    channel = Timed(shop, [ChannelError("slow", retry_after=300)])
    ask_one(shop, channel)
    shop.cycles(40, channel=channel)
    assert len(channel.tries) == 2
    assert gaps(channel)[0] >= 300
    assert len(channel.sent) == 1


def test_waits_double_after_each_failure_and_are_never_less_than_a_minute(shop: Shop) -> None:
    channel = Timed(shop, [ChannelError("down")] * 3)
    ask_one(shop, channel)
    shop.cycles(60, channel=channel)
    assert [g >= want for g, want in zip(gaps(channel), (60, 120, 240), strict=True)] == [True] * 3
    assert len(channel.sent) == 1


def test_a_refusal_writes_one_notice_and_nothing_more_is_sent_by_the_process(shop: Shop) -> None:
    channel = RecordingChannel([ChannelError("the token is not valid", permanent=True)])
    first = ask_one(shop, channel, "one")
    second = shop.submit("two", at=shop.wall())
    shop.until(lambda: waiting(shop, second))
    said: list[str] = []
    shop.cycles(30, channel=channel, say=said.append)
    assert channel.sent == []
    refusals = [n for n in shop.heard.notices if n.reason == REFUSED_REASON]
    assert len(refusals) == 1
    assert len([line for line in said if "refused" in line]) == 1
    assert not any("token is not valid" in line for line in said)
    stored = [shop.backend.outbox.get(question_key(shop, run)) for run in (first, second)]
    errors = [d.error for d in stored if d is not None]
    assert errors == ["ChannelRefused"]


class Boom:
    def send(self, message: Message) -> None:
        raise RuntimeError("sk-live-secret in the reply")


def test_a_channel_that_raises_something_unexpected_stops_nothing_else(shop: Shop) -> None:
    asks = ask_one(shop, RecordingChannel())
    shop.script = GOOD
    good = shop.submit("good", at=shop.wall())
    said: list[str] = []
    shop.until(
        lambda: shop.state(good) is RunState.COMPLETED_WITH_PR,
        channel=Boom(),
        say=said.append,
    )
    assert waiting(shop, asks)
    assert any("RuntimeError" in line for line in said)
    assert not any("sk-live" in line for line in said)


def outbox_file(shop: Shop, key: str) -> Any:
    return shop.root / "outbox" / f"{hashlib.sha256(key.encode()).hexdigest()}.json"


def test_a_damaged_delivery_skips_that_one_message_and_the_rest_go(shop: Shop) -> None:
    channel = RecordingChannel()
    first = ask_one(shop, channel, "one")
    second = shop.submit("two", at=shop.wall())
    shop.until(lambda: waiting(shop, second))
    outbox_file(shop, question_key(shop, first)).write_text("{")
    said: list[str] = []
    shop.cycles(5, channel=channel, say=said.append)
    assert keys(channel) == [question_key(shop, second)]
    assert len([line for line in said if "damaged" in line]) == 1


def test_an_outbox_that_is_unavailable_costs_the_cycle_its_messages_and_nothing_else(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    asks = ask_one(shop, channel)
    shop.script = GOOD
    good = shop.submit("good", at=shop.wall())

    def unavailable(keys: Any) -> Any:
        raise StoreUnavailableError("throttled")

    monkeypatch.setattr(shop.backend.outbox, "known", unavailable)
    said: list[str] = []
    shop.until(
        lambda: shop.state(good) is RunState.COMPLETED_WITH_PR,
        channel=channel,
        say=said.append,
    )
    assert channel.sent == []
    assert any("StoreUnavailableError" in line for line in said)
    monkeypatch.undo()
    shop.loop(channel=channel)
    assert question_key(shop, asks) in keys(channel)


def test_a_message_waiting_out_a_backoff_is_dropped_when_its_condition_ends(shop: Shop) -> None:
    channel = RecordingChannel([ChannelError("down")])
    run = ask_one(shop, channel)
    shop.loop(channel=channel)
    assert channel.sent == []
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    shop.records.answer_question(question, "The check", OWNER, shop.wall())
    shop.wall.jump(timedelta(minutes=5))
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR, channel=channel)
    shop.cycles(5, channel=channel)
    assert about(channel, Kind.QUESTION) == []
    assert kinds(channel) == [Kind.RUN_FINISHED]


def test_a_cycle_sends_two_and_the_rest_wait_for_the_next(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    runs = [shop.submit(name, at=shop.wall()) for name in ("a", "b", "c")]
    shop.until(lambda: all(shop.state(r) is RunState.COMPLETED_WITH_PR for r in runs))
    shop.loop(channel=channel)
    assert len(channel.sent) == 2
    shop.loop(channel=channel)
    assert len(channel.sent) == 3
    assert len(set(keys(channel))) == 3

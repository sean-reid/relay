"""The month's limit reaches the owner's phone: once a month, and only when the loop's own hold is on."""

from datetime import timedelta

from loop_support import Shop
from pushover_server import Server
from pushover_server import pushover as pushover
from recording_channel import RecordingChannel
from slice_support import OWNER
from telling_support import about, keys, start

from relay_controller.channels import PushoverChannel
from relay_controller.held import MONTH_ACTOR
from relay_controller.messages import Kind
from relay_domain.outbox import DeliveryState


def hold(shop: Shop) -> None:
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())


def release(shop: Shop) -> None:
    shop.backend.control.set_store(False, MONTH_ACTOR, shop.wall())


def settle(shop: Shop, channel: RecordingChannel, cycles: int = 20) -> None:
    shop.cycles(cycles, channel=channel)
    shop.loop(channel=channel)


def test_a_hold_with_no_run_is_told_once_with_its_key_link_and_urgency(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    shop.loop(channel=channel)
    (message,) = channel.sent
    assert message.kind is Kind.MONTH_LIMIT
    assert message.key == "month/2026-11"
    assert message.link == "/budget"
    assert message.urgent
    delivery = shop.backend.outbox.get(message.key)
    assert delivery is not None
    assert delivery.state is DeliveryState.SENT

    settle(shop, channel)
    assert keys(channel) == ["month/2026-11"]


def test_the_message_reaches_pushover_urgent_with_the_budget_page(
    shop: Shop, pushover: Server
) -> None:
    channel = PushoverChannel(
        "app-token", "user-key", base_url=pushover.base_url, dashboard="https://relay.example/app"
    )
    start(shop, channel)
    hold(shop)
    shop.cycles(5, channel=channel)
    (seen,) = pushover.seen
    assert seen.form["priority"] == "1"
    assert seen.form["url"] == "https://relay.example/app/budget"
    assert seen.form["title"] == "The monthly budget is used up"


def test_a_hold_lifted_and_set_again_in_the_same_month_is_not_told_twice(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    shop.loop(channel=channel)
    shop.backend.control.set_store(False, OWNER, shop.wall())
    shop.wall.jump(timedelta(hours=1))
    shop.loop(channel=channel)
    hold(shop)
    settle(shop, channel)
    assert keys(channel) == ["month/2026-11"]


def test_a_hold_in_the_next_month_is_told_again(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    shop.loop(channel=channel)
    release(shop)
    shop.wall.jump(timedelta(days=21))
    shop.loop(channel=channel)
    hold(shop)
    settle(shop, channel)
    assert keys(channel) == ["month/2026-11", "month/2026-12"]


def test_the_owners_pause_taking_over_the_hold_is_not_told(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    shop.backend.control.set_store(True, OWNER, shop.wall())
    settle(shop, channel)
    assert channel.sent == []


def test_the_owners_pause_after_the_hold_was_told_adds_nothing(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    shop.loop(channel=channel)
    shop.backend.control.set_store(True, OWNER, shop.wall())
    settle(shop, channel)
    assert len(about(channel, Kind.MONTH_LIMIT)) == 1


def test_a_hold_from_before_the_cutover_is_not_told(shop: Shop) -> None:
    hold(shop)
    shop.wall.jump(timedelta(hours=1))
    channel = RecordingChannel()
    start(shop, channel)
    settle(shop, channel)
    assert channel.sent == []


def test_a_store_that_is_not_held_tells_nothing(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    settle(shop, channel)
    assert channel.sent == []


def test_a_control_that_cannot_be_read_tells_nothing_about_the_month(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    hold(shop)
    (shop.root / "control.json").write_text("{")
    shop.loop(channel=channel)
    assert channel.sent == []

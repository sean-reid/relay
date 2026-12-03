"""The sender over a real file outbox and the real SnsChannel: what settles and what waits."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber
from loop_support import Heard

from relay_controller.messages import Ident, Kind, Message, compose, run_key
from relay_controller.sending import MAX_TRIES, Sender
from relay_controller.sns_channel import SnsChannel
from relay_domain.outbox import DeliveryState, Failed, Sent
from relay_domain.states import RunState
from relay_store.backend import file_backend

TOPIC = "arn:aws:sns:eu-west-2:123456789012:relay-owner"
START = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)


def message(number: int) -> Message:
    run = Ident(f"run-{number}")
    return compose(
        Kind.RUN_FINISHED,
        run_key(run, RunState.MERGED),
        project=Ident("demo"),
        run_id=run,
        state=RunState.MERGED,
        at=START + timedelta(seconds=number),
    )


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        client = boto3.client(
            "sns", region_name="eu-west-2", aws_access_key_id="test", aws_secret_access_key="test"
        )
        self.stubber = Stubber(client)
        self.now = START
        self.heard = Heard()
        self.said: list[str] = []
        self.backend = file_backend(tmp_path / "store")
        self.sender = Sender(
            self.backend.outbox,
            SnsChannel(TOPIC, client=client),
            self.heard,
            lambda: self.now,
            self.said.append,
        )

    def state(self, due: Message) -> DeliveryState | None:
        found = self.backend.outbox.get(due.key)
        return None if found is None else found.state


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_a_notice_the_topic_took_settles(rig: Rig) -> None:
    due = [message(1)]
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        rig.sender.send(due)
    assert rig.state(due[0]) is DeliveryState.SENT
    assert rig.sender.settled(due)


def test_a_notice_the_topic_may_still_take_is_not_settled_and_is_tried_again_after_its_wait(
    rig: Rig,
) -> None:
    due = [message(1)]
    rig.stubber.add_client_error(
        "publish", "Throttled", "slow", 429, response_meta={"HTTPHeaders": {"retry-after": "7"}}
    )
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        rig.sender.send(due)
        assert not rig.sender.settled(due)
        rig.now += timedelta(seconds=6)
        rig.sender.send(due)
        assert not rig.sender.settled(due)
        rig.now += timedelta(minutes=2)
        rig.sender.send(due)
    assert rig.state(due[0]) is DeliveryState.SENT
    assert rig.sender.settled(due)


def test_a_notice_the_topic_refused_for_good_settles_without_being_sent(rig: Rig) -> None:
    due = [message(1)]
    rig.stubber.add_client_error("publish", "NotFound", "no such topic", 404)
    with rig.stubber:
        rig.sender.send(due)
    assert rig.state(due[0]) is DeliveryState.FAILED
    assert rig.sender.settled(due)


def test_three_refusals_in_a_row_stop_the_sender_and_the_notice_names_the_topic(rig: Rig) -> None:
    due = [message(number) for number in range(1, 4)]
    for _ in due:
        rig.stubber.add_client_error("publish", "NotFound", "no such topic", 404)
    with rig.stubber:
        for _ in range(3):
            rig.sender.send(due)
            rig.now += timedelta(hours=1)
    assert rig.sender.settled(due)
    (notice,) = rig.heard.notices
    assert "topic" in notice.reason
    assert "token" not in notice.reason


def restarted(rig: Rig) -> Sender:
    return Sender(
        rig.backend.outbox,
        SnsChannel(TOPIC, client=rig.stubber.client),
        rig.heard,
        lambda: rig.now,
        rig.said.append,
    )


def count_publishes(rig: Rig) -> list[int]:
    calls: list[int] = []
    rig.stubber.client.meta.events.register(
        "before-parameter-build.sns.Publish", lambda **_: calls.append(1)
    )
    return calls


def dropped_lines(rig: Rig) -> list[str]:
    return [said for said in rig.said if "undeliverable" in said]


def test_a_refusal_says_its_code_but_not_the_message(rig: Rig) -> None:
    due = [message(1)]
    rig.stubber.add_client_error("publish", "InvalidParameter", "bad", 400)
    with rig.stubber:
        rig.sender.send(due)
    assert rig.state(due[0]) is DeliveryState.FAILED
    assert rig.backend.outbox.get(due[0].key).error == "ChannelRefused"  # type: ignore[union-attr]
    (line,) = dropped_lines(rig)
    assert "InvalidParameter" in line
    assert due[0].title not in line
    assert due[0].body not in line


def test_a_denied_publish_is_tried_again_and_goes_once_the_role_may_publish(rig: Rig) -> None:
    due = [message(1)]
    rig.stubber.add_client_error("publish", "AuthorizationError", "not allowed", 403)
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        rig.sender.send(due)
        assert not rig.sender.settled(due)
        assert rig.backend.outbox.get(due[0].key).error == "ChannelError"  # type: ignore[union-attr]
        rig.now += timedelta(minutes=2)
        rig.sender.send(due)
    assert rig.state(due[0]) is DeliveryState.SENT
    assert rig.heard.notices == []


def test_three_denials_in_a_row_do_not_stop_the_sender(rig: Rig) -> None:
    due = [message(1)]
    for _ in range(3):
        rig.stubber.add_client_error("publish", "AccessDenied", "not allowed", 403)
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        for _ in range(4):
            rig.sender.send(due)
            rig.now += timedelta(minutes=5)
    assert rig.heard.notices == []
    assert rig.state(due[0]) is DeliveryState.SENT


def test_a_notice_denied_for_thirty_minutes_is_dropped_here_and_stays_failed_in_the_store(
    rig: Rig,
) -> None:
    due = [message(1)]
    calls = count_publishes(rig)
    for _ in range(60):
        rig.stubber.add_client_error("publish", "AccessDenied", "no", 403)
    with rig.stubber:
        while not rig.sender.settled(due) and rig.now < START + timedelta(hours=2):
            rig.sender.send(due)
            rig.now += timedelta(minutes=1)
    assert rig.sender.settled(due)
    assert START + timedelta(minutes=30) <= rig.now < START + timedelta(minutes=32)
    assert len(calls) == 5
    assert len(dropped_lines(rig)) == 1
    kept = rig.backend.outbox.get(due[0].key)
    assert kept is not None
    assert (kept.state, kept.error) == (DeliveryState.FAILED, "ChannelError")


def test_a_later_process_tries_a_dropped_notice_again_and_it_goes_once_the_cause_is_fixed(
    rig: Rig,
) -> None:
    due = [message(1)]
    for _ in range(5):
        rig.stubber.add_client_error("publish", "AccessDenied", "no", 403)
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        while not rig.sender.settled(due) and rig.now < START + timedelta(hours=2):
            rig.sender.send(due)
            rig.now += timedelta(minutes=1)
        rig.now += timedelta(hours=3)
        later = restarted(rig)
        later.send(due)
    assert rig.state(due[0]) is DeliveryState.SENT
    assert later.settled(due)


def test_the_twentieth_failure_in_all_drops_the_notice_after_one_try_in_a_new_process(
    rig: Rig,
) -> None:
    due = [message(1)]
    for number in range(MAX_TRIES - 1):
        rig.backend.outbox.record(
            due[0].key, due[0].kind.value, Failed("ChannelError"), START + timedelta(seconds=number)
        )
    rig.now = START + timedelta(minutes=20)
    calls = count_publishes(rig)
    rig.stubber.add_client_error("publish", "InternalError", "down", 500)
    with rig.stubber:
        rig.sender.send(due)
    assert len(calls) == 1
    assert rig.sender.settled(due)
    assert len(dropped_lines(rig)) == 1
    assert rig.backend.outbox.get(due[0].key).tries == MAX_TRIES  # type: ignore[union-attr]


def test_a_stored_failure_with_many_tries_over_a_long_span_still_gets_a_try(rig: Rig) -> None:
    due = [message(1)]
    for number in range(25):
        rig.backend.outbox.record(
            due[0].key, due[0].kind.value, Failed("ChannelError"), START + timedelta(minutes=number)
        )
    rig.now = START + timedelta(hours=5)
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        rig.sender.send(due)
        assert dropped_lines(rig) == []
    assert rig.state(due[0]) is DeliveryState.SENT


def test_one_failure_hours_before_a_sleep_does_not_count_against_this_process(
    rig: Rig,
) -> None:
    due = [message(1)]
    rig.backend.outbox.record(due[0].key, due[0].kind.value, Failed("ChannelError"), START)
    rig.now = START + timedelta(hours=6)
    rig.stubber.add_client_error("publish", "InternalError", "down", 500)
    with rig.stubber:
        rig.sender.send(due)
    assert not rig.sender.settled(due)
    assert dropped_lines(rig) == []


def test_a_drop_is_not_said_for_a_delivery_another_process_has_sent(rig: Rig) -> None:
    due = [message(1)]
    outbox, key, kind = rig.backend.outbox, due[0].key, due[0].kind.value
    for number in range(MAX_TRIES - 1):
        outbox.record(key, kind, Failed("ChannelError"), START + timedelta(seconds=number))
    rig.now = START + timedelta(minutes=20)

    def sent_elsewhere(**_: object) -> None:
        outbox.record(key, kind, Sent(), rig.now)

    rig.stubber.client.meta.events.register("before-parameter-build.sns.Publish", sent_elsewhere)
    rig.stubber.add_client_error("publish", "InternalError", "down", 500)
    with rig.stubber:
        rig.sender.send(due)
    assert dropped_lines(rig) == []
    assert rig.sender.settled(due)

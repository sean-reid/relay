"""The sender over a real file outbox and the real SnsChannel: what settles and what waits."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber
from loop_support import Heard

from relay_controller.messages import Ident, Kind, Message, compose, run_key
from relay_controller.sending import Sender
from relay_controller.sns_channel import SnsChannel
from relay_domain.outbox import DeliveryState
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


def test_a_role_mid_change_does_not_stop_the_sender_and_the_notice_goes_once_it_may_publish(
    rig: Rig,
) -> None:
    due = [message(1)]
    for _ in range(3):
        rig.stubber.add_client_error("publish", "AuthorizationError", "not allowed", 403)
    rig.stubber.add_response("publish", {"MessageId": "m-1"})
    with rig.stubber:
        for _ in range(4):
            rig.sender.send(due)
            assert rig.heard.notices == []
            rig.now += timedelta(hours=1)
    assert rig.state(due[0]) is DeliveryState.SENT
    assert rig.sender.settled(due)

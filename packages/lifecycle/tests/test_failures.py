"""A call that fails before the start must not stop the start, and nothing unread raises an alarm."""

import time
from datetime import timedelta
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import ANY

import relay_lifecycle.handler as handler
from relay_lifecycle.aws import Aws
from relay_lifecycle.connection import open_store
from relay_store.errors import StoreError
from rig_fixture import INSTANCE, INSTANCE_NAME, LIMIT_NAME, Rig
from s3_server import closed_endpoint


def unreadable(rig: Rig) -> None:
    """A store whose table does not exist: every read is refused with a non-retryable error."""
    rig.store = open_store({**rig.environ, "RELAY_TABLE_NAME": "no-such-table"})


def limit_fails(rig: Rig, code: str = "AccessDeniedException") -> None:
    rig.stubs[1].add_response(
        "get_parameter",
        {"Parameter": {"Name": INSTANCE_NAME, "Type": "String", "Value": INSTANCE}},
        {"Name": INSTANCE_NAME},
    )
    rig.stubs[1].add_client_error("get_parameter", code, expected_params={"Name": LIMIT_NAME})


def test_a_failed_limit_read_does_not_stop_the_start(rig: Rig) -> None:
    rig.submit()
    limit_fails(rig)
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    found = rig.tick()
    assert (found["start"], found["started"], found["limit"]) == (True, True, None)


def test_a_store_error_that_is_not_unavailable_still_starts_then_raises(rig: Rig) -> None:
    unreadable(rig)
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    with pytest.raises(StoreError):
        rig.tick()
    assert "StartInstances" in rig.operations
    assert rig.messages() == []


def test_a_slow_store_is_cut_off_by_the_budget_and_the_machine_starts(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.submit()
    monkeypatch.setattr(handler, "STORE_SECONDS", 0.3)
    rig.store.records.client.meta.events.register(  # type: ignore[attr-defined]
        "before-call.dynamodb.*", lambda **_: time.sleep(0.25)
    )
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    began = time.monotonic()
    with pytest.raises(StoreError):
        rig.tick()
    assert time.monotonic() - began < 3
    assert "StartInstances" in rig.operations
    assert rig.operations.count("Query") + rig.operations.count("GetItem") <= 3


def test_a_running_machine_with_no_readable_record_raises_no_alarm(rig: Rig) -> None:
    unreadable(rig)
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    with pytest.raises(StoreError):
        rig.tick()
    assert rig.messages() == []


def test_an_unreadable_record_keeps_a_start_failed_alert_quiet(rig: Rig) -> None:
    unreadable(rig)
    rig.parameters()
    rig.instance("terminated", rig.now - timedelta(days=1))
    with pytest.raises(StoreError):
        rig.tick()
    assert rig.messages() == []


def test_an_incomplete_listing_never_claims_work_is_waiting(rig: Rig) -> None:
    rig.store = open_store({**rig.environ, "RELAY_AWS_ENDPOINT_DYNAMODB": closed_endpoint()})
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    with pytest.raises(StoreError):
        rig.tick()
    assert rig.messages() == []


def test_a_failed_publish_leaves_no_record_of_the_alert(rig: Rig) -> None:
    rig.parameters()
    rig.instance("terminated", rig.now - timedelta(days=1))
    rig.stubs[2].add_client_error(
        "publish",
        "InternalError",
        expected_params={
            "TopicArn": rig.environ["RELAY_TOPIC_ARN"],
            "Message": ANY,
            "MessageAttributes": ANY,
        },
    )
    with pytest.raises(ClientError):
        rig.tick()
    assert rig.store.lifecycle.read() is None
    rig.parameters()
    rig.instance("terminated", rig.now - timedelta(days=1))
    rig.message()
    assert rig.tick(rig.now + timedelta(minutes=5))["notice"] == "raise start_failed"


@pytest.mark.parametrize("code", ["InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"])
def test_an_instance_ec2_does_not_know_is_no_instance(rig: Rig, code: str) -> None:
    rig.parameters()
    rig.stubs[0].add_client_error(
        "describe_instances", code, expected_params={"InstanceIds": [INSTANCE]}
    )
    rig.message()
    found = rig.tick()
    assert (found["state"], found["start"], found["notice"]) == (
        "none",
        False,
        "raise start_failed",
    )


def test_a_reply_with_no_instances_is_no_instance(rig: Rig) -> None:
    rig.parameters()
    rig.stubs[0].add_response(
        "describe_instances", {"Reservations": []}, {"InstanceIds": [INSTANCE]}
    )
    rig.message()
    assert rig.tick()["state"] == "none"


def test_a_failed_describe_starts_nothing_and_raises(rig: Rig) -> None:
    rig.submit()
    rig.parameters()
    rig.stubs[0].add_client_error(
        "describe_instances", "UnauthorizedOperation", expected_params={"InstanceIds": [INSTANCE]}
    )
    with pytest.raises(ClientError):
        rig.tick()
    assert "StartInstances" not in rig.operations
    assert "Query" not in rig.operations


class DeadStart:
    """EC2 whose describe is the stubbed service and whose start reaches nothing."""

    def __init__(self, stubbed: Any) -> None:
        self.stubbed = stubbed
        session: Any = boto3.session.Session(
            aws_access_key_id="fakeaccesskey",
            aws_secret_access_key="fakesecretkey",
            region_name="us-east-1",
        )
        self.dead = session.client(
            "ec2",
            endpoint_url=closed_endpoint(),
            config=Config(connect_timeout=1, retries={"total_max_attempts": 1}),
        )

    def describe_instances(self, **kwargs: Any) -> Any:
        return self.stubbed.describe_instances(**kwargs)

    def start_instances(self, **kwargs: Any) -> Any:
        return self.dead.start_instances(**kwargs)


def test_a_start_that_never_gets_through_is_left_to_the_next_tick(rig: Rig) -> None:
    rig.submit()
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.ec2 = DeadStart(rig.ec2)
    found = rig.tick()
    assert (found["start"], found["started"], found["notice"]) == (True, False, None)
    assert found["start_error"] == "EndpointConnectionError"
    assert rig.messages() == []
    assert rig.store.lifecycle.read() is None


def test_the_aws_class_names_the_error_of_a_dead_start(rig: Rig) -> None:
    dead = DeadStart(rig.ec2)
    result = Aws(dead, rig.ssm, rig.sns).start(INSTANCE)
    assert result.error == "EndpointConnectionError"
    assert result.settles

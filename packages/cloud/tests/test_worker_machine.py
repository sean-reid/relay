"""What `update` reads of the worker machine, against the stand-in's EC2."""

import boto3
import pytest
from botocore.stub import Stubber

from aws_sandbox import REGION, Sandbox
from relay_cloud import update, worker_release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from stand_in_world import Moto


def test_a_machine_ec2_does_not_know_is_gone_and_a_read_that_fails_does_not_claim_nothing_changed(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint))
    assert worker_release.machine_state(connection, "i-0123456789abcdef0") == "terminated"
    moto.deny("ec2:DescribeInstances")
    try:
        with pytest.raises(CloudError) as error:
            worker_release.machine_state(connection, "i-0123456789abcdef0")
    finally:
        moto.allow("ec2:DescribeInstances")
    assert str(error.value) == (
        "I couldn't read whether the worker machine i-0123456789abcdef0 is running."
    )


class Inventory:
    """Only what `update` asks of the state: the worker's id."""

    def __init__(self, instance: str) -> None:
        self.instance = instance

    def attribute(self, kind: str, name: str, key: str) -> str:
        return self.instance


def test_only_a_machine_ec2_does_not_know_is_gone_and_any_other_error_is_a_failed_read() -> None:
    ec2 = boto3.client(
        "ec2", region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x"
    )

    class Wired:
        def client(self, name: str) -> object:
            return ec2

    with Stubber(ec2) as stub:
        stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
        assert worker_release.machine_state(Wired(), "i-1") == "terminated"  # type: ignore[arg-type]
        stub.add_client_error("describe_instances", "InvalidInstanceID.Malformed")
        with pytest.raises(CloudError, match="I couldn't read whether the worker machine"):
            worker_release.machine_state(Wired(), "i-1")  # type: ignore[arg-type]


def test_a_machine_that_is_shutting_down_is_gone_and_one_that_wakes_after_the_yes_is_refused(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint))
    made = moto.client("ec2").run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1)
    instance = made["Instances"][0]["InstanceId"]
    state = Inventory(instance)
    moto.client("ec2").stop_instances(InstanceIds=[instance])
    update._require_asleep(connection, state)  # type: ignore[arg-type]
    moto.client("ec2").start_instances(InstanceIds=[instance])
    with pytest.raises(CloudError, match=r"is running\. It takes a new release only when"):
        update._require_asleep(connection, state)  # type: ignore[arg-type]
    monkeypatch.setattr(worker_release, "machine_state", lambda *_: "shutting-down")
    assert update._awake(connection, state) is None  # type: ignore[arg-type]
    assert "is gone" in str(update._gone(connection, state))  # type: ignore[arg-type]

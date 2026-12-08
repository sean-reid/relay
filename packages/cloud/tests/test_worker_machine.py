"""What `update` reads of the worker machine, against the stand-in's EC2."""

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import worker_release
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

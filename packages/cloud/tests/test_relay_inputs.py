"""The optional inputs of infra/relay, planned set and not set on a stack that calls it."""

import re
from pathlib import Path

import pytest
from module_caller import Caller, created

from aws_sandbox import REGION, Sandbox
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, require_programs

pytestmark = pytest.mark.tofu

NETWORK = {
    "aws_vpc.worker[0]",
    "aws_internet_gateway.worker[0]",
    "aws_subnet.worker[0]",
    "aws_route_table.worker[0]",
    "aws_route_table_association.worker[0]",
    "aws_security_group.worker[0]",
    "aws_default_security_group.worker[0]",
}


def caller(world: tuple[Moto, Sandbox], tmp_path: Path) -> Caller:
    require_programs()
    moto, sandbox = world
    found = Caller(tmp_path, sandbox, StandIn(moto.endpoint))
    found.init()
    return found


def test_the_worker_gets_its_own_network_unless_a_subnet_and_group_are_given(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    moto, _ = world
    ec2 = moto.client("ec2")
    vpc = ec2.create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"]
    other = ec2.create_vpc(CidrBlock="10.2.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.1.0.0/24", AvailabilityZone="us-west-2b")
    subnet_id = subnet["Subnet"]["SubnetId"]
    group = ec2.create_security_group(GroupName="mine", Description="mine", VpcId=vpc)["GroupId"]
    elsewhere = ec2.create_security_group(GroupName="far", Description="far", VpcId=other)[
        "GroupId"
    ]
    call = caller(world, tmp_path)

    own = created(call.plan())
    assert set(own) >= NETWORK

    network = {"subnet_id": subnet_id, "security_group_id": group}
    given = created(call.plan(worker_network=network))
    assert not NETWORK & set(given)
    assert given["aws_instance.worker[0]"]["subnet_id"] == subnet_id
    assert given["aws_instance.worker[0]"]["vpc_security_group_ids"] == [group]
    assert given["aws_ebs_volume.worker_data[0]"]["availability_zone"] == "us-west-2b"

    pinned = created(call.plan(worker_network=network, worker_availability_zone="us-west-2b"))
    assert pinned["aws_ebs_volume.worker_data[0]"]["availability_zone"] == "us-west-2b"

    assert "security_group_id" in call.refused(worker_network={"subnet_id": subnet_id})
    assert "has no effect unless worker_enabled" in call.refused(
        worker_network=network, worker_enabled=False
    )
    assert "must look like subnet-" in call.refused(
        worker_network={"subnet_id": "vpc-1234abcd", "security_group_id": group}
    )
    assert "must look like sg-" in call.refused(
        worker_network={"subnet_id": subnet_id, "security_group_id": "subnet-1234abcd"}
    )
    assert "is not the zone of the worker_network subnet" in call.refused(
        worker_network=network, worker_availability_zone="us-west-2c"
    )
    assert "not in the same VPC as its subnet" in call.refused(
        worker_network={"subnet_id": subnet_id, "security_group_id": elsewhere}
    )


def test_every_resource_that_takes_tags_gets_the_callers_tags(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    call = caller(world, tmp_path)

    plain = created(call.plan())
    tagged = created(call.plan(tags={"team": "research", "Name": "mine"}))
    assert plain.keys() == tagged.keys()
    taking = [address for address, values in tagged.items() if "tags_all" in values]
    assert len(taking) > 40
    for address in taking:
        assert tagged[address]["tags_all"].get("team") == "research", address
        assert "team" not in (plain[address].get("tags_all") or {}), address
    assert tagged["aws_vpc.worker[0]"]["tags_all"]["Name"] == "relay-worker"

    assert "cannot start with aws:" in call.refused(tags={"aws:cloudformation:stack-name": "x"})


def test_every_role_gets_the_permissions_boundary_when_one_is_given(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    call = caller(world, tmp_path)
    boundary = f"arn:aws:iam::{ACCOUNT}:policy/team-boundary"

    free = created(call.plan())
    bounded = created(call.plan(permissions_boundary_arn=boundary))
    roles = [address for address in bounded if address.startswith("aws_iam_role.")]
    declared = sum(
        len(re.findall(r'^resource "aws_iam_role"', path.read_text(), re.MULTILINE))
        for path in (find().root / "infra" / "relay").glob("*.tf")
    )
    assert len(roles) == declared == 8
    for address in roles:
        assert bounded[address]["permissions_boundary"] == boundary, address
        assert free[address]["permissions_boundary"] is None, address

    assert "must be the ARN of an IAM policy" in call.refused(permissions_boundary_arn="boundary")


def test_every_alarm_goes_to_the_topic_given_and_the_modules_alarm_topic_is_not_made(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    call = caller(world, tmp_path)
    topic = f"arn:aws:sns:{REGION}:{ACCOUNT}:team-alarms"
    own = {"aws_sns_topic.notify_alarms[0]", "aws_sns_topic_subscription.notify_alarms_email[0]"}

    free = created(call.plan())
    assert own <= set(free)

    given = created(call.plan(alarm_topic={"arn": topic}))
    assert not own & set(given)
    alarms = [a for a in given if a.startswith("aws_cloudwatch_metric_alarm.")]
    declared_alarms = sum(
        len(re.findall(r'^resource "aws_cloudwatch_metric_alarm"', path.read_text(), re.MULTILINE))
        for path in (find().root / "infra" / "relay").glob("*.tf")
    )
    assert len(alarms) == declared_alarms
    for address in alarms:
        assert given[address]["alarm_actions"] == [topic], address
    assert given["aws_sns_topic.owner"]["name"] == "relay-owner"

    assert "must be the ARN of an SNS topic" in call.refused(alarm_topic={"arn": "team-alarms"})
    far = f"arn:aws:sns:eu-west-1:{ACCOUNT}:team-alarms"
    assert "alarm_topic is in another region" in call.refused(alarm_topic={"arn": far})
    assert "has no effect unless worker_enabled" in call.refused(
        alarm_topic={"arn": topic}, worker_enabled=False
    )


def test_the_module_refuses_another_account_or_region_than_the_one_it_was_made_for(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    call = caller(world, tmp_path)
    assert created(call.plan(expected_account_id=ACCOUNT, expected_region=REGION))
    wrong = call.refused(expected_account_id="999999999999")
    assert f"These credentials are for account {ACCOUNT}" in wrong
    assert "expected_account_id is 999999999999" in wrong
    elsewhere = call.refused(expected_region="eu-west-1")
    assert f"The aws provider is in {REGION}" in elsewhere
    assert "must be a 12 digit account id" in call.refused(expected_account_id="abc")


def test_the_module_refuses_a_us_east_1_provider_that_is_in_another_region(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    call = Caller(tmp_path, sandbox, StandIn(moto.endpoint), east_region="eu-west-1")
    call.init()
    said = call.refused()
    assert "The us_east_1 provider is in eu-west-1" in said

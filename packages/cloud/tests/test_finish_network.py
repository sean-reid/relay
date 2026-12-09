"""`finish` for a block that uses the owner's own subnet: the worker is in the subnet's zone, which
is not the zone `module` recorded, and the outputs say so."""

import json
from pathlib import Path

import pytest
from module_caller import require
from module_run import (
    ARGS,
    apply_block,
    block_of,
    record_of,
    sandbox_for,
    with_worker_network,
)

from aws_sandbox import REGION
from stand_in_world import Moto, Terminal, require_programs, run_with_yes

pytestmark = pytest.mark.tofu


def test_a_worker_in_the_zone_of_the_owner_s_own_subnet_is_accepted(
    stand_in_server: Moto, tmp_path: Path
) -> None:
    require_programs()
    require("tofu")
    moto = stand_in_server
    sandbox = sandbox_for(moto, tmp_path / "owner")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    ec2 = moto.client("ec2")
    vpc = ec2.create_vpc(CidrBlock="10.9.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.9.0.0/24", AvailabilityZone=f"{REGION}b")
    group = ec2.create_security_group(GroupName="mine", Description="mine", VpcId=vpc)["GroupId"]
    block = with_worker_network(block_of(first), subnet["Subnet"]["SubnetId"], group)
    _, text = apply_block(moto, sandbox, block, tmp_path)
    values = json.loads(text)
    assert values["worker_zone"] == f"{REGION}b"
    assert record_of(moto)["zone"] == f"{REGION}a"
    file = tmp_path / "outputs.json"
    file.write_text(text)
    args = ["--profile", "stand-in", "--region", REGION, "--github-app", "skip"]
    terminal = Terminal(sandbox, [*args, "--outputs", str(file)], command="finish")
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Sign in as" in done.output

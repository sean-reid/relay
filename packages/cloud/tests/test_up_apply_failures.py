"""A create that fails without Ctrl-C is finished by the next run, and a taint in the bucket's
own state is finished too."""

import json

import pytest
from cut_checks import POOL, STATE_BUCKET, finish_line, one_of_everything, platform_state

from aws_sandbox import REGION, Sandbox
from relay_cloud import states
from stand_in_world import ACCOUNT, Moto, Terminal, run_with_yes

pytestmark = pytest.mark.tofu

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]


def test_a_create_that_fails_without_ctrl_c_is_finished_by_the_next_run(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.drop("cognito-idp:DescribeUserPool")
    failed = run_with_yes(sandbox, ARGS)
    assert failed.code == 1, failed.output[-3000:]
    assert "OpenTofu failed while applying the plan" in failed.output
    assert "Whatever it already created stays" in failed.output
    assert "Traceback" not in failed.output
    assert POOL in states.tainted_names(platform_state(moto))
    moto.undrop("cognito-idp:DescribeUserPool")
    resumed = Terminal(sandbox, ARGS)
    resumed.wait_for("Type yes to go ahead")
    assert POOL in finish_line(resumed.output)
    resumed.send("yes")
    assert resumed.finish().code == 0
    one_of_everything(moto)


def test_a_tainted_resource_in_the_buckets_own_state_is_finished_too(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS, stop_after="bucket").code == 3
    state_file = (
        sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-{REGION}-relay" / "bootstrap"
    ) / "terraform.tfstate"
    document = json.loads(state_file.read_text())
    for resource in document["resources"]:
        if resource["type"] == "aws_s3_bucket_versioning":
            resource["instances"][0]["status"] = "tainted"
    state_file.write_text(json.dumps(document))
    terminal = Terminal(sandbox, ARGS, stop_after="bucket")
    terminal.wait_for("Type yes to go ahead")
    assert "aws_s3_bucket_versioning.state" in finish_line(terminal.output)
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 3, done.output[-4000:]
    assert states.tainted(state_file.read_text()) == []
    status = moto.client("s3").get_bucket_versioning(Bucket=STATE_BUCKET)["Status"]
    assert status == "Enabled"

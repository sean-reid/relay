"""A create that is cut short is finished by the next run, in place, and never replaced.

The stand-in holds or drops one answer so that the cut always lands inside the create, not by
timing. OpenTofu saves a resource whose create was interrupted as tainted, and its next plan
would delete and create it; the command plans as if it were whole and then untaints it.
"""

import json
import time

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket, existing, states
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    run_with_yes,
    wait_until_only_held_creates_remain,
)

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
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
TOPIC = "aws_sns_topic.owner"
TABLE = "aws_dynamodb_table.main"
POOL = "aws_cognito_user_pool.main"
CASES = {
    "topic": ("sns:GetTopicAttributes", TOPIC, "aws_sns_topic."),
    "table": ("dynamodb:DescribeTable", TABLE, TABLE),
}


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def one_of_everything(moto: Moto) -> None:
    assert len(moto.client("sns").list_topics()["Topics"]) == 2
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    names = [f["FunctionName"] for f in moto.client("lambda").list_functions()["Functions"]]
    assert sorted(names) == [
        "relay-api",
        "relay-github-token",
        "relay-lifecycle",
        "relay-notify",
    ]
    assert len(moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]) == 1
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    assert states.tainted_names(platform_state(moto)) == []


def finish_line(output: str) -> str:
    """The line that names what an earlier run left half made, whether it is finished or kept."""
    marks = ("Finish:", "Kept as it is:")
    return next(line for line in output.splitlines() if line.strip().startswith(marks))


def wait_after(terminal: Terminal, marker: str, text: str, seconds: float = 300) -> None:
    deadline = time.monotonic() + seconds
    while text not in terminal.output.partition(marker)[2]:
        assert time.monotonic() < deadline, terminal.output[-2000:]
        terminal._read(0.2)


@pytest.mark.parametrize("case", list(CASES))
def test_a_create_cut_short_by_ctrl_c_is_finished_in_place_by_the_next_run(
    world: tuple[Moto, Sandbox], case: str
) -> None:
    moto, sandbox = world
    action, address, held = CASES[case]
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    moto.hold(action)
    terminal.send("yes")
    moto.wait_held(action)
    wait_until_only_held_creates_remain(terminal, (held,))
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    terminal.send("\x03")
    terminal.wait_for("Stopping OpenTofu now")
    cut = terminal.finish()
    moto.release(action)
    assert cut.code == 130, cut.output[-3000:]
    assert address in states.tainted_names(platform_state(moto))

    resumed = Terminal(sandbox, ARGS)
    resumed.wait_for("Type yes to go ahead")
    assert address in finish_line(resumed.output)
    assert "which an earlier run left half made" in finish_line(resumed.output)
    assert "0 to delete" in resumed.output
    resumed.send("yes")
    done = resumed.finish()
    assert done.code == 0, done.output[-4000:]
    one_of_everything(moto)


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


def test_a_table_created_in_aws_but_never_recorded_is_named_and_left_alone(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.drop("dynamodb:CreateTable")
    failed = run_with_yes(sandbox, ARGS)
    assert failed.code == 1, failed.output[-3000:]
    assert TABLE not in states.tainted_names(platform_state(moto))
    assert ("aws_dynamodb_table", "relay-main") not in existing.recorded(platform_state(moto))
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    moto.undrop("dynamodb:CreateTable")
    again = run_with_yes(sandbox, ARGS)
    assert again.code == 1, again.output[-3000:]
    assert "the table relay-main is in the account" in again.output
    assert "does not record it" in again.output
    assert "won't adopt or delete it" in again.output
    assert "Type yes" not in again.output
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]


def test_the_first_ctrl_c_during_an_apply_lets_it_finish_and_stops_before_the_next_step(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for("Applying the plan.")
    wait_after(terminal, "Applying the plan.", ": Creating...")
    terminal.send("\x03")
    interrupted = terminal.finish()
    assert interrupted.code == 130, interrupted.output[-3000:]
    assert "Stopping an apply halfway is not safe" in interrupted.output
    assert "Stopping OpenTofu now" not in interrupted.output
    assert "Traceback" not in interrupted.output
    assert states.tainted_names(platform_state(moto)) == []
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    pool = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    assert moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"] == []
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-3000:]
    assert "Finish:" not in resumed.output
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
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert "aws_s3_bucket_versioning.state" in finish_line(terminal.output)
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-4000:]
    assert states.tainted(state_file.read_text()) == []
    status = moto.client("s3").get_bucket_versioning(Bucket=STATE_BUCKET)["Status"]
    assert status == "Enabled"

"""A run that stops anywhere can be run again, and the second run finishes the job."""

import time

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, Terminal, emails, objects, run_with_yes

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
STEPS = ["bucket", "packages", "settings", "apply", "login", "dashboard", "env"]


def finished(moto: Moto, sandbox: Sandbox) -> None:
    s3 = moto.client("s3")
    names = [b["Name"] for b in s3.list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=dashboard)["Contents"]]
    assert {"index.html", "config.json", "sw.js"} <= set(keys)
    pool = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    users = moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"]
    assert emails(users) == ["owner@example.com"]
    assert (sandbox.home / ".relay" / "env").is_file()
    settings = s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")
    assert b"owner@example.com" in settings["Body"].read()


@pytest.mark.parametrize("step", STEPS)
def test_a_run_that_stops_after_a_step_is_finished_by_the_next_one(
    world: tuple[Moto, Sandbox], step: str
) -> None:
    moto, sandbox = world
    stopped = run_with_yes(sandbox, ARGS, stop_after=step)
    assert stopped.code == 3, stopped.output[-3000:]
    assert f"stopped after {step}" in stopped.output
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
    assert "refus" not in resumed.output.lower()
    finished(moto, sandbox)
    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0
    assert "Nothing to change" in again.output


def test_a_step_that_really_fails_halfway_is_carried_on_after_the_cause_is_fixed(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    logs = moto.client("logs")
    logs.create_log_group(logGroupName="/aws/lambda/relay-api")
    failed = run_with_yes(sandbox, ARGS)
    assert failed.code == 1, failed.output[-3000:]
    assert "OpenTofu failed while applying the plan" in failed.output
    assert "Traceback" not in failed.output
    state = [o["Key"] for o in moto.client("s3").list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "platform/terraform.tfstate" in state
    logs.delete_log_group(logGroupName="/aws/lambda/relay-api")
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
    finished(moto, sandbox)
    assert objects(moto)


def test_a_ctrl_c_in_the_middle_of_an_apply_lets_tofu_finish_and_a_rerun_makes_no_duplicates(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for("Applying the plan.")
    deadline = time.monotonic() + 300
    while ": Creating..." not in terminal.output.split("Applying the plan.")[1]:
        assert time.monotonic() < deadline, terminal.output[-2000:]
        terminal._read(0.2)
    terminal.send("\x03")
    interrupted = terminal.finish()
    assert interrupted.code == 130, interrupted.output[-3000:]
    assert "OpenTofu is finishing the resource it is on" in interrupted.output
    assert "Press Ctrl-C again to force it" in interrupted.output
    assert "Traceback" not in interrupted.output
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
    finished(moto, sandbox)
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    assert len(moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]) == 1
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    assert len(moto.client("lambda").list_functions()["Functions"]) == 1

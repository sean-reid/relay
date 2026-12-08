"""A run that stops anywhere is carried on by the next one.

The stops are chained on one install: each run stops after the next step, so every stop is
followed by a run that carries on past it, and the last run finishes the job.
"""

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, emails, run_with_yes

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
STEPS = ["bucket", "packages", "settings", "secrets", "apply", "login", "dashboard", "env"]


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


def test_a_run_that_stops_after_each_step_is_carried_on_by_the_next_one(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    for step in STEPS:
        stopped = run_with_yes(sandbox, ARGS, stop_after=step)
        assert stopped.code == 3, f"after {step}: {stopped.output[-3000:]}"
        assert f"stopped after {step}" in stopped.output
        assert "I changed nothing" not in stopped.output
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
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
    assert "something it was creating already exists" in failed.output
    assert "I don't adopt or delete anything" in failed.output
    assert "Traceback" not in failed.output
    state = [o["Key"] for o in moto.client("s3").list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "platform/terraform.tfstate" in state
    logs.delete_log_group(logGroupName="/aws/lambda/relay-api")
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
    finished(moto, sandbox)

"""A step that really fails halfway is carried on by the next run once the cause is fixed, and a
table that AWS made but OpenTofu never recorded is named and left alone."""

import pytest
from cut_checks import TABLE, platform_state
from install_checks import STATE_BUCKET, finished

from aws_sandbox import REGION, Sandbox
from relay_cloud import existing, states
from stand_in_world import Moto, run_with_yes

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

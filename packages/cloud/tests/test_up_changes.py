"""What a second run does when the answers differ from the first."""

import dataclasses

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    run_with_yes,
    run_without_terminal,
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


def test_a_different_env_file_is_left_alone(world: tuple[Moto, Sandbox]) -> None:
    _, sandbox = world
    env = sandbox.home / ".relay" / "env"
    env.parent.mkdir(mode=0o700)
    env.write_text("RELAY_API_URL=https://other.example.com\n")
    env.chmod(0o600)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]
    assert env.read_text() == "RELAY_API_URL=https://other.example.com\n"
    beside = env.with_name(f"env.{ACCOUNT}-{REGION}-relay")
    assert beside.read_text().startswith("RELAY_API_URL=https://")
    assert "left it alone" in done.output


def test_a_terminal_is_asked_for_what_the_flags_left_out(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ["--profile", "stand-in", "--region", REGION])
    terminal.wait_for("Your email address")
    terminal.send("not an address")
    terminal.wait_for("That is not valid")
    terminal.send("owner@example.com")
    terminal.wait_for("Monthly limit on model spend, in USD [5]")
    terminal.send("")
    terminal.wait_for("Type yes to go ahead")
    assert "Limit on model spend: $5 a month" in terminal.output
    terminal.send("no")
    assert terminal.finish().code == 1
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_second_prefix_does_not_pick_up_the_first_ones_bootstrap_state(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    first = run_with_yes(sandbox, ARGS, stop_after="bucket")
    assert first.code == 3, first.output[-3000:]
    second = run_with_yes(sandbox, [*ARGS, "--name-prefix", "other"], stop_after="bucket")
    assert second.code == 3, second.output[-3000:]
    assert "would delete or replace" not in second.output
    names = sorted(b["Name"] for b in moto.client("s3").list_buckets()["Buckets"])
    assert len(names) == 2
    assert names == sorted([bucket.name_for(ACCOUNT, REGION, p) for p in ("relay", "other")])
    cloud = sandbox.home / ".relay" / "cloud"
    assert {p.name for p in cloud.iterdir() if p.name != "plugins"} == {
        f"{ACCOUNT}-{REGION}-relay",
        f"{ACCOUNT}-{REGION}-other",
    }


def test_a_deployment_in_another_region_is_refused_before_the_yes(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.client("iam").create_role(RoleName="relay-api", AssumeRolePolicyDocument="{}")
    other = ["--profile", "stand-in", "--region", "eu-west-1", "--email", "owner@example.com"]
    done = run_with_yes(sandbox, [*other, "--month-limit-usd", "5"])
    assert done.code == 1, done.output[-3000:]
    assert "the IAM role relay-api" in done.output
    assert "Type yes" not in done.output
    assert moto.client("s3", region_name="eu-west-1").list_buckets()["Buckets"] == []


def test_an_exported_local_endpoint_is_refused_up_front(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    env = {**sandbox.env, "RELAY_AWS_ENDPOINT_S3": "http://127.0.0.1:9"}
    exported = dataclasses.replace(sandbox, env=env)
    done = run_without_terminal(exported, ARGS)
    assert done.code == 1
    assert "RELAY_AWS_ENDPOINT_S3 is set" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_state_bucket_name_taken_in_another_account_is_refused(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    elsewhere = moto.client("sts").assume_role(
        RoleArn="arn:aws:iam::210987654321:role/elsewhere", RoleSessionName="xx"
    )["Credentials"]
    foreign = moto.client(
        "s3",
        elsewhere["AccessKeyId"],
        elsewhere["SecretAccessKey"],
        aws_session_token=elsewhere["SessionToken"],
    )
    name = bucket.name_for(ACCOUNT, REGION, "relay")
    foreign.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "is taken" in done.output
    assert "Type yes" not in done.output

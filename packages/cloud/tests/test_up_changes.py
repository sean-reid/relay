"""What a second run does when the answers differ from the first."""

import dataclasses

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    objects,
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


def test_an_in_place_update_is_shown_and_needs_a_yes(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    tags = [{"Key": "project", "Value": "elsewhere"}]
    moto.client("s3").put_bucket_tagging(Bucket=dashboard, Tagging={"TagSet": tags})
    before = objects(moto)
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert "0 to create, 2 to update in place, 0 to delete" in terminal.output, terminal.output
    assert "    aws_s3_bucket.dashboard (tags_all" in terminal.output
    assert "    aws_s3_bucket_policy.dashboard" in terminal.output
    assert "Emails to" not in terminal.output
    assert "Login: create" not in terminal.output
    assert objects(moto) == before
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Sign in as owner@example.com." in done.output
    assert "temporary password" not in done.output.split("Type yes")[1]
    again = run_with_yes(sandbox, ARGS)
    assert "Nothing to change" in again.output


def test_a_new_month_limit_that_the_running_api_would_not_see_is_refused(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    before = objects(moto)
    done = run_with_yes(sandbox, [*ARGS[:-1], "9"])
    assert done.code == 1, done.output[-3000:]
    assert "deploy_api.py --republish" in done.output
    assert "Type yes" not in done.output
    assert objects(moto) == before


def test_a_plan_that_replaces_something_is_refused_and_nothing_moves(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    topic = moto.client("sns").list_topics()["Topics"][0]["TopicArn"]
    before = moto.client("sns").list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    other = ["--profile", "stand-in", "--region", REGION, "--email", "other@example.com"]
    done = run_with_yes(sandbox, other)
    assert done.code == 1, done.output[-3000:]
    assert "would delete or replace" in done.output
    assert "aws_sns_topic_subscription.owner_email" in done.output
    assert "Type yes" not in done.output
    after = moto.client("sns").list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    assert [s["Endpoint"] for s in after] == [s["Endpoint"] for s in before]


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
    assert "Month limit on model spend: $5" in terminal.output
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


def test_a_key_added_under_relay_and_a_missing_env_file_do_not_stop_a_rerun(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    moto.client("ssm").put_parameter(
        Name="/relay/secrets/model_key", Value="not-a-real-key", Type="SecureString"
    )
    (sandbox.home / ".relay" / "env").unlink()
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
    assert "was missing, so I wrote it" in done.output
    assert (sandbox.home / ".relay" / "env").is_file()
    assert "stopped after it created" not in done.output


def test_when_only_the_login_is_left_nothing_is_uploaded_or_stored(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    cognito = moto.client("cognito-idp")
    pool = cognito.list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    for user in cognito.list_users(UserPoolId=pool)["Users"]:
        cognito.admin_delete_user(UserPoolId=pool, Username=user["Username"])
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert "Login: create the user owner@example.com." in terminal.output
    assert "API package: upload" not in terminal.output
    assert "Settings: store" not in terminal.output
    assert "a temporary password from Cognito." in terminal.output
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Uploading the API package" not in done.output
    assert cognito.list_users(UserPoolId=pool)["Users"]

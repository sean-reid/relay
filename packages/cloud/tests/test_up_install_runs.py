"""Runs of an install that is refused, fails, or is already there. The other cases are in
test_up_install.py."""

import dataclasses
from pathlib import Path

import pytest
from stand_in_state import Standard, make_shims
from up_install_world import (
    ARGS,
    LOGIN_COMMAND,
    SUBSCRIPTION,
    Installed,
    finish_line,
    platform_state,
    set_taint,
    subscription_arns,
)

from aws_sandbox import PROVIDER_KEY, REGION
from relay_cloud import states
from stand_in_world import (
    ACCOUNT,
    Terminal,
    run_with_yes,
)

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(standard: Standard) -> Installed:
    standard.restore()
    return Installed(standard.moto, standard.sandbox, standard.first)


def test_no_child_of_a_run_sees_the_variable_that_holds_the_key(
    installed: Installed, tmp_path: Path
) -> None:
    sandbox = installed.sandbox
    shims = make_shims(tmp_path / "bin", tmp_path / "records")
    env = {**sandbox.env, "PATH": f"{shims}:{sandbox.env['PATH']}"}
    assert env["RELAY_TEST_PROVIDER_KEY"] == PROVIDER_KEY
    flags = ["--provider-key-env", "RELAY_TEST_PROVIDER_KEY", "--replace-provider-key"]
    done = run_with_yes(dataclasses.replace(sandbox, env=env), [*ARGS, *flags])
    assert done.code == 0, done.output[-3000:]
    ssm = installed.moto.client("ssm")
    stored = ssm.get_parameter(Name="/relay/secrets/provider-api-key", WithDecryption=True)
    assert stored["Parameter"]["Version"] == 2
    seen = sorted((tmp_path / "records").iterdir())
    assert {path.name.split(".")[0] for path in seen} >= {"git", "tofu"}
    assert len(seen) > 10
    for path in seen:
        text = path.read_text()
        assert "RELAY_TEST_PROVIDER_KEY=" not in text, path.name
        assert PROVIDER_KEY not in text, path.name


def test_a_taint_alone_is_a_finish_and_not_a_replacement(installed: Installed) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    before = subscription_arns(moto)
    set_taint(moto, SUBSCRIPTION, on=True)
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert SUBSCRIPTION in finish_line(terminal.output)
    assert "Nothing to change" not in terminal.output
    terminal.send("yes")
    assert terminal.finish().code == 0
    assert states.tainted_names(platform_state(moto)) == []
    assert subscription_arns(moto) == before


def test_a_taint_with_a_real_reason_to_replace_is_still_refused(installed: Installed) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    before = subscription_arns(moto)
    set_taint(moto, SUBSCRIPTION, on=True)
    try:
        other = ["--profile", "stand-in", "--region", REGION, "--email", "other@example.com"]
        done = run_with_yes(sandbox, [*other, "--month-limit-usd", "5"])
        assert done.code == 1, done.output[-3000:]
        assert "would delete or replace" in done.output
        assert SUBSCRIPTION in done.output
        assert "Type yes" not in done.output
        assert subscription_arns(moto) == before
        assert states.tainted_names(platform_state(moto)) == [SUBSCRIPTION]
    finally:
        set_taint(moto, SUBSCRIPTION, on=False)


def test_an_apply_that_fails_after_the_untaint_is_carried_on_by_the_next_run(
    installed: Installed,
) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    moto.client("s3").put_bucket_tagging(
        Bucket=dashboard, Tagging={"TagSet": [{"Key": "project", "Value": "elsewhere"}]}
    )
    before = subscription_arns(moto)
    set_taint(moto, SUBSCRIPTION, on=True)
    writes = ("s3:PutBucketTagging", "s3:TagResource", "s3:PutBucketPolicy")
    for action in writes:
        moto.drop(action)
    try:
        failed = run_with_yes(sandbox, ARGS)
    finally:
        for action in writes:
            moto.undrop(action)
    assert failed.code == 1, failed.output[-3000:]
    assert "Finish:" in failed.output or "Kept as it is:" in failed.output
    assert "OpenTofu failed while applying the plan" in failed.output
    assert states.tainted_names(platform_state(moto)) == []
    assert subscription_arns(moto) == before
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-3000:]
    assert "Kept as it is:" not in resumed.output
    assert subscription_arns(moto) == before
    again = run_with_yes(sandbox, ARGS)
    assert "Nothing to change" in again.output


def test_a_second_user_pool_the_state_does_not_hold_stops_the_run_and_is_named(
    installed: Installed,
) -> None:
    idp = installed.moto.client("cognito-idp")
    extra = idp.create_user_pool(PoolName="relay-owner")["UserPool"]["Id"]
    try:
        done = run_with_yes(installed.sandbox, ARGS)
    finally:
        idp.delete_user_pool(UserPoolId=extra)
    assert done.code == 1, done.output[-3000:]
    assert f"the user pool relay-owner ({extra}) is in the account" in done.output
    assert "does not record it" in done.output
    assert "can't tell it from another thing that uses the name" in done.output
    assert "Type yes" not in done.output
    assert "didn't make" not in done.output


def test_a_second_http_api_the_state_does_not_hold_stops_the_run_and_is_named(
    installed: Installed,
) -> None:
    gateway = installed.moto.client("apigatewayv2")
    extra = gateway.create_api(Name="relay-api", ProtocolType="HTTP")["ApiId"]
    try:
        done = run_with_yes(installed.sandbox, ARGS)
    finally:
        gateway.delete_api(ApiId=extra)
    assert done.code == 1, done.output[-3000:]
    assert f"the HTTP API relay-api ({extra}) is in the account" in done.output
    assert "Type yes" not in done.output


def test_a_second_distribution_the_state_does_not_hold_stops_the_run_and_is_named(
    installed: Installed,
) -> None:
    cloudfront = installed.moto.client("cloudfront")
    config = {
        "CallerReference": "extra",
        "Comment": "relay dashboard",
        "Enabled": False,
        "Origins": {
            "Quantity": 1,
            "Items": [
                {
                    "Id": "o",
                    "DomainName": "example.com",
                    "CustomOriginConfig": {
                        "HTTPPort": 80,
                        "HTTPSPort": 443,
                        "OriginProtocolPolicy": "https-only",
                    },
                }
            ],
        },
        "DefaultCacheBehavior": {
            "TargetOriginId": "o",
            "ViewerProtocolPolicy": "allow-all",
            "MinTTL": 0,
            "ForwardedValues": {"QueryString": False, "Cookies": {"Forward": "none"}},
        },
    }
    extra = cloudfront.create_distribution(DistributionConfig=config)["Distribution"]["Id"]
    try:
        done = run_with_yes(installed.sandbox, ARGS)
    finally:
        tag = cloudfront.get_distribution_config(Id=extra)["ETag"]
        cloudfront.delete_distribution(Id=extra, IfMatch=tag)
    assert done.code == 1, done.output[-3000:]
    assert f"the distribution relay dashboard ({extra}) is in the account" in done.output
    assert "Type yes" not in done.output


def test_a_different_env_file_is_left_alone(installed: Installed) -> None:
    sandbox = installed.sandbox
    env = sandbox.home / ".relay" / "env"
    env.write_text("RELAY_API_URL=https://other.example.com\n")
    env.chmod(0o600)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]
    assert env.read_text() == "RELAY_API_URL=https://other.example.com\n"
    beside = env.with_name(f"env.{ACCOUNT}-{REGION}-relay")
    assert beside.read_text().startswith("RELAY_API_URL=https://")
    assert "left it alone" in done.output
    assert done.output.rstrip().endswith(f"After the cp above, run {LOGIN_COMMAND}")

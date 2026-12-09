"""Everything that is true of an installed deployment.

The session's one real install is made once, and each test starts from it as it was left."""

import dataclasses
import json
import os
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest
from stand_in_state import Standard, digest, make_shims

from aws_sandbox import PROVIDER_KEY, REGION, Sandbox
from relay_cloud import bucket, states
from stand_in_world import (
    ACCOUNT,
    Moto,
    Result,
    Terminal,
    emails,
    objects,
    run_with_yes,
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
SUBSCRIPTION = "aws_sns_topic_subscription.owner_email"


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    first: Result


@pytest.fixture
def installed(standard: Standard) -> Installed:
    standard.restore()
    return Installed(standard.moto, standard.sandbox, standard.first)


def head() -> str:
    root = Path(__file__).resolve().parents[3]
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def cloud_dir(sandbox: Sandbox) -> Path:
    return sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-{REGION}-relay"


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def set_taint(moto: Moto, address: str, on: bool) -> None:
    document = json.loads(platform_state(moto))
    kind, name = address.split(".", 1)
    for resource in document["resources"]:
        if resource["type"] == kind and resource["name"] == name:
            for instance in resource["instances"]:
                if on:
                    instance["status"] = "tainted"
                else:
                    instance.pop("status", None)
    moto.client("s3").put_object(
        Bucket=STATE_BUCKET, Key="platform/terraform.tfstate", Body=json.dumps(document).encode()
    )


def subscription_arns(moto: Moto) -> list[str]:
    sns = moto.client("sns")
    topic = sns.list_topics()["Topics"][0]["TopicArn"]
    found = sns.list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    return [s["SubscriptionArn"] for s in found]


def finish_line(output: str) -> str:
    marks = ("Finish:", "Kept as it is:")
    return next(line for line in output.splitlines() if line.strip().startswith(marks))


LOGIN_COMMAND = (
    "`uv run agentctl login` in this folder so this computer can submit work. "
    "It opens your browser."
)
LOGIN_LINE = f"Run {LOGIN_COMMAND}"
FIRST_RUN_CLOSING = (
    "First, sign in at the dashboard and set your password.\n"
    f"Then run {LOGIN_COMMAND}\n"
    "Then run /handoff in a project."
)


def test_a_fresh_install_builds_everything_and_records_it(installed: Installed) -> None:
    moto, sandbox, first = installed.moto, installed.sandbox, installed.first
    assert first.code == 0, first.output[-4000:]
    s3 = moto.client("s3")
    assert s3.get_bucket_versioning(Bucket=STATE_BUCKET)["Status"] == "Enabled"
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "platform/terraform.tfstate" in keys
    assert "settings/platform.json" in keys
    assert any(key.startswith("artifacts/relay-api-") for key in keys)
    settings = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    )
    assert settings["owner_email"] == "owner@example.com"
    assert settings["worker_enabled"] is True
    assert settings["worker_release"] == head()
    assert settings["worker_zone"] == "us-west-2a"
    assert "RELAY_TEST_PROVIDER_KEY" not in json.dumps(settings)
    assert sandbox.env["RELAY_TEST_PROVIDER_KEY"] not in json.dumps(settings)
    names = [b["Name"] for b in s3.list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    assert "index.html" in [o["Key"] for o in s3.list_objects_v2(Bucket=dashboard)["Contents"]]
    pools = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
    users = moto.client("cognito-idp").list_users(UserPoolId=pools[0]["Id"])["Users"]
    assert emails(users) == ["owner@example.com"]
    assert (sandbox.home / ".relay" / "env").read_text().startswith("RELAY_API_URL=")
    assert moto.client("lambda").get_function(FunctionName="relay-api")
    package = Path(__file__).resolve().parents[3] / "dist" / "relay-api.zip"
    with zipfile.ZipFile(package) as archive:
        unreadable = [i.filename for i in archive.infolist() if not (i.external_attr >> 16) & 0o004]
    assert unreadable == []
    assert first.output.replace("\r\n", "\n").rstrip().endswith(FIRST_RUN_CLOSING)


def test_files_under_the_cloud_directory_are_private(installed: Installed) -> None:
    root = cloud_dir(installed.sandbox)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    seen = 0
    for path in root.rglob("*"):
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            assert mode == 0o700, path
        elif not mode & stat.S_IXUSR:
            assert mode == 0o600, path
            seen += 1
    assert seen > 5
    env = installed.sandbox.home / ".relay" / "env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_a_repeat_changes_nothing_and_says_so_whatever_else_is_found_beside_it(
    installed: Installed,
) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    moto.client("ssm").put_parameter(
        Name="/relay/secrets/model_key", Value="not-a-real-key", Type="SecureString"
    )
    (sandbox.home / ".relay" / "env").unlink()
    before = objects(moto)
    loose = next(cloud_dir(sandbox).rglob("bootstrap/terraform.tfstate"))
    loose.chmod(0o644)
    second = run_with_yes(sandbox, ARGS)
    assert second.code == 0, second.output[-4000:]
    assert "Nothing to change" in second.output, second.output
    assert stat.S_IMODE(loose.stat().st_mode) == 0o600
    assert "Type yes" not in second.output
    assert objects(moto) == before
    assert "was missing, so I wrote it" in second.output
    assert second.output.rstrip().endswith(LOGIN_LINE)
    assert (sandbox.home / ".relay" / "env").is_file()
    assert "stopped after it created" not in second.output


def test_an_in_place_update_is_shown_with_its_attributes_and_needs_a_yes(
    installed: Installed,
) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    tags = [{"Key": "project", "Value": "elsewhere"}]
    moto.client("s3").put_bucket_tagging(Bucket=dashboard, Tagging={"TagSet": tags})
    before = objects(moto)
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert "0 to create, 2 to update in place, 0 to delete" in terminal.output, terminal.output
    assert "    aws_s3_bucket.dashboard (tags" in terminal.output
    assert "    aws_s3_bucket_policy.dashboard" in terminal.output
    assert "Emails to" not in terminal.output
    assert "Login: create" not in terminal.output
    assert objects(moto) == before
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Sign in as owner@example.com." in done.output
    assert "temporary password" not in done.output.split("Type yes")[1]


def test_when_only_the_login_is_left_nothing_is_uploaded_or_stored(installed: Installed) -> None:
    moto, sandbox = installed.moto, installed.sandbox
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


def test_a_plan_that_replaces_something_is_refused_and_nothing_moves(
    installed: Installed,
) -> None:
    moto = installed.moto
    before = subscription_arns(moto)
    other = ["--profile", "stand-in", "--region", REGION, "--email", "other@example.com"]
    done = run_with_yes(installed.sandbox, [*other, "--month-limit-usd", "5"])
    assert done.code == 1, done.output[-3000:]
    assert "would delete or replace" in done.output
    assert f"aws_sns_topic_subscription.{SUBSCRIPTION.split('.')[1]}" in done.output
    assert "Type yes" not in done.output
    assert subscription_arns(moto) == before
    assert states.tainted_names(platform_state(moto)) == []


def test_a_restore_puts_back_everything_the_install_made(standard: Standard) -> None:
    standard.restore()
    assert digest(standard.moto) == standard.digest
    moto = standard.moto
    moto.client("sns").delete_topic(
        TopicArn=moto.client("sns").list_topics()["Topics"][0]["TopicArn"]
    )
    moto.client("logs").delete_log_group(logGroupName="/aws/lambda/relay-api")
    moto.client("iam").delete_role_policy(RoleName="relay-api", PolicyName="api")
    moto.client("ec2").stop_instances(
        InstanceIds=[
            i["InstanceId"]
            for r in moto.client("ec2").describe_instances()["Reservations"]
            for i in r["Instances"]
        ]
    )
    assert digest(moto) != standard.digest
    standard.restore()
    assert digest(moto) == standard.digest


def test_no_program_the_first_install_started_saw_the_key_and_an_apply_was_among_them(
    standard: Standard,
) -> None:
    seen = sorted(standard.records.iterdir())
    names = {path.name.split(".")[0] for path in seen}
    built_here = os.environ.get("RELAY_TEST_SHARED_BUILD") != "1"
    needed = {"git", "tofu", "node", "npm", "uv", "zip"} if built_here else {"git", "tofu"}
    assert names >= needed, names
    assert len(seen) > 10
    applies = [p for p in seen if p.name.startswith("tofu.") and "ARGS: apply" in p.read_text()]
    assert len(applies) >= 2, "the bucket's apply and the platform's apply were not both seen"
    for path in seen:
        assert PROVIDER_KEY not in path.read_text(), path.name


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

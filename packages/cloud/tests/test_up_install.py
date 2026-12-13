"""Everything that is true of an installed deployment.

The session's one real install is made once, and each test starts from it as it was left."""

import json
import os
import stat
import zipfile
from pathlib import Path

import pytest
from stand_in_state import Standard, digest
from up_install_world import (
    ARGS,
    FIRST_RUN_CLOSING,
    LOGIN_LINE,
    STATE_BUCKET,
    SUBSCRIPTION,
    Installed,
    cloud_dir,
    finish_line,
    head,
    platform_state,
    set_taint,
    subscription_arns,
)

from aws_sandbox import PROVIDER_KEY, REGION
from relay_cloud import states
from stand_in_world import (
    Terminal,
    emails,
    objects,
    run_with_yes,
)

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(standard: Standard) -> Installed:
    standard.restore()
    return Installed(standard.moto, standard.sandbox, standard.first)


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

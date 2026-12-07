"""`status` against an install that the real `up` made in the stand-in, with the real command.

It must change nothing: every call that reaches the stand-in is logged by the server, and a test
fails if any of them could write. Nothing here reads a secret either, which the log shows by the
parameter calls it holds."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from an_install import (
    APP_SECRET,
    READ_ARGS,
    STATE_BUCKET,
    Installed,
    install,
)
from api_stand_in import Api
from github_stand_in import GitHub

from aws_sandbox import PROVIDER_KEY, REGION
from relay_cloud import bucket, settings
from stand_in_world import ACCOUNT, Moto, Result, is_write, run_without_terminal

pytestmark = pytest.mark.tofu

OTHER = "210987654321"
REPOSITORIES = "sean-reid/relay,sean-reid/site"


@pytest.fixture(scope="module")
def github() -> Iterator[GitHub]:
    found = GitHub()
    yield found
    found.stop()


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    found = Api()
    yield found
    found.stop()


@pytest.fixture(scope="module")
def installed(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory, github: GitHub
) -> Installed:
    return install(stand_in_server, tmp_path_factory.mktemp("status"), github.endpoint)


@pytest.fixture(autouse=True)
def _tidy(installed: Installed, api: Api, github: GitHub) -> Iterator[None]:
    """Every test starts signed out, with no notice confirmed and a quiet API."""
    installed.sign_out()
    installed.moto.unconfirm_notices()
    api.refuse.clear()
    api.asked.clear()
    github.asked.clear()
    yield
    installed.sign_out()


def status(
    installed: Installed, api: Api, args: list[str] | None = None, *, at: str | None = None
) -> Result:
    """Runs the command and leaves the stand-in's log holding only what the command called."""
    sandbox = installed.with_env(RELAY_TEST_API=at or api.url)
    installed.moto.forget_calls()
    api.asked.clear()
    done = run_without_terminal(sandbox, args or READ_ARGS, command="status")
    assert "Traceback" not in done.output
    return done


def changed_nothing(installed: Installed, api: Api) -> None:
    assert installed.moto.writes() == []
    assert api.writes() == []


def complete(installed: Installed, api: Api) -> None:
    """Everything `status` can read is there and fine, and the owner is signed in."""
    installed.sign_in()
    installed.store_app()
    installed.allow_repositories(REPOSITORIES)
    installed.moto.confirm_notices("relay-owner")
    installed.moto.confirm_notices("relay-owner-alarms")
    two_hours = datetime.now(UTC) - timedelta(hours=2)
    api.worker = {"state": "asleep", "since": two_hours.isoformat(), "reason": "idle"}


def test_a_real_install_reads_as_one_screen_and_nothing_is_written(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    done = status(installed, api)
    assert done.code == 0, done.output
    out = done.output
    since = datetime.fromisoformat(api.worker["since"])
    release = installed.moto.client("ssm").get_parameter(Name="/relay/host/release")["Parameter"]
    assert out.startswith(f"relay in account {ACCOUNT}, {REGION} (prefix relay)\n")
    assert f"Asleep since {since:%H:%M} UTC" in out
    assert "because it had no work. It wakes when there is work." in out
    assert "The machine is running. Last heard from" in out
    assert (
        f"API 0.14.2. The newest release is 0.15.0. Worker is set to release "
        f"{release['Value'][:12]}, level with main."
    ) in out
    assert installed.output("dashboard_url") in out
    assert "owner@example.com has confirmed the notice emails." in out
    assert "owner@example.com has confirmed the alarm emails." in out
    assert "An App is stored: its id and key are in Parameter Store." in out
    assert "Allowed repositories: sean-reid/relay, sean-reid/site." in out
    assert "$1.20 of $5 model spend this month ($0.40 held for work in progress)." in out
    assert "Nothing in AWS was changed." in out
    assert APP_SECRET not in out
    assert PROVIDER_KEY not in out
    changed_nothing(installed, api)


def test_what_reached_the_stand_in_and_the_api_was_only_reads(
    installed: Installed, api: Api, github: GitHub
) -> None:
    complete(installed, api)
    assert status(installed, api).code == 0
    calls = installed.moto.calls()
    assert calls, "the log is empty, so the check of writes proves nothing"
    assert not [call for call in calls if is_write(call)]
    assert {method for method, _, _ in api.asked} == {"GET"}
    assert {path for _, path, _ in api.asked} == {"/health", "/worker", "/budget"}
    assert [token for _, path, token in api.asked if path == "/health"] == [None]
    assert {path.split("/")[1] for path, _ in github.asked} == {"repos"}


def test_no_secret_is_decrypted_and_none_is_asked_for_by_name(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    assert status(installed, api).code == 0
    asked = [call for call in installed.moto.calls() if call["action"].startswith("ssm:")]
    assert asked
    for call in asked:
        assert "WithDecryption" not in call["body"] or '"WithDecryption":false' in call["body"], (
            call
        )
        if call["action"] == "ssm:GetParameter":
            assert "/relay/secrets/" not in call["body"], call


def test_the_write_check_sees_a_write_when_one_arrives(installed: Installed) -> None:
    installed.moto.forget_calls()
    installed.moto.client("ssm").put_parameter(Name="/probe", Value="x", Type="String")
    try:
        assert [c["action"] for c in installed.moto.writes()] == ["ssm:PutParameter"]
    finally:
        installed.moto.client("ssm").delete_parameter(Name="/probe")


def test_without_a_sign_in_it_says_what_it_could_not_read_and_the_command_that_signs_in(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    installed.sign_out()
    done = status(installed, api)
    assert done.code == 3, done.output
    out = done.output
    assert "Couldn't ask the worker what it is doing" in out
    assert "The machine is running. Last heard from" in out
    assert "Couldn't read this month's spend" in out
    assert "The limit is set to $5." in out
    assert "uv run agentctl login" in out
    assert "API 0.14.2." in out
    assert [token for _, _, token in api.asked] == [None]
    changed_nothing(installed, api)


def test_a_login_that_ran_out_is_a_missing_one(installed: Installed, api: Api) -> None:
    complete(installed, api)
    installed.sign_in(lifetime=-60)
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "Couldn't ask the worker what it is doing" in done.output
    assert "uv run agentctl login" in done.output
    assert {path for _, path, _ in api.asked} == {"/health"}


def test_an_api_that_does_not_answer_is_not_shown_as_fine(installed: Installed, api: Api) -> None:
    complete(installed, api)
    done = status(installed, api, at="http://127.0.0.1:9")
    assert done.code == 3, done.output
    assert "Couldn't ask the worker what it is doing" in done.output
    assert "Couldn't read the API's version" in done.output
    assert "Couldn't read this month's spend" in done.output
    assert "asleep" not in done.output.lower()
    changed_nothing(installed, api)


def test_one_line_that_fails_does_not_hide_the_others(installed: Installed, api: Api) -> None:
    complete(installed, api)
    api.refuse["/budget"] = 500
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "Couldn't read this month's spend" in done.output
    assert "because it had no work" in done.output


def test_an_email_nobody_clicked_is_not_confirmed(installed: Installed, api: Api) -> None:
    complete(installed, api)
    installed.moto.unconfirm_notices()
    done = status(installed, api)
    assert done.code == 3, done.output
    assert (
        "The notice emails to owner@example.com are NOT confirmed: open the message from AWS "
        "and click Confirm."
    ) in done.output
    assert "has confirmed" not in done.output


def test_without_an_app_or_a_repository_it_says_so(installed: Installed, api: Api) -> None:
    complete(installed, api)
    ssm = installed.moto.client("ssm")
    ssm.delete_parameters(Names=["/relay/secrets/github-app-id", "/relay/secrets/github-app-key"])
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "No GitHub App is stored." in done.output
    assert "Allowed repositories" not in done.output


def test_a_release_github_does_not_know_is_said_so(
    installed: Installed, api: Api, github: GitHub
) -> None:
    complete(installed, api)
    release = installed.moto.client("ssm").get_parameter(Name="/relay/host/release")["Parameter"]
    github.answers[release["Value"]] = 404
    try:
        done = status(installed, api)
    finally:
        github.answers.clear()
    assert done.code == 3, done.output
    assert "which GitHub's main doesn't have" in done.output


@contextmanager
def altered(installed: Installed, key: str, change: str, to: str) -> Iterator[None]:
    """The object in the state bucket with `change` replaced by `to`, put back afterwards."""
    s3 = installed.moto.client("s3", region_name="us-east-1")
    original = s3.get_object(Bucket=STATE_BUCKET, Key=key)["Body"].read().decode()
    assert change in original, f"{change!r} is not in {key}"
    s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=original.replace(change, to))
    try:
        yield
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=original)


def refused(installed: Installed, api: Api, message: str, args: list[str] | None = None) -> None:
    complete(installed, api)
    done = status(installed, api, args)
    assert done.code == 1, done.output
    assert message in done.output
    assert "relay in account" not in done.output
    assert "I changed nothing" in done.output
    changed_nothing(installed, api)


def test_another_prefix_finds_nothing_here(installed: Installed, api: Api) -> None:
    refused(
        installed,
        api,
        "there is no state bucket",
        [*READ_ARGS, "--name-prefix", "other"],
    )


def test_another_region_finds_nothing_here(installed: Installed, api: Api) -> None:
    refused(
        installed,
        api,
        "there is no state bucket",
        ["--profile", "stand-in", "--region", "us-east-1"],
    )


def test_another_account_finds_nothing_here_and_a_squatter_on_its_bucket_name_is_refused(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    moto = installed.moto
    keys = moto.client("sts").assume_role(
        RoleArn=f"arn:aws:iam::{OTHER}:role/elsewhere", RoleSessionName="swap"
    )["Credentials"]
    moto.client(
        "iam",
        key=keys["AccessKeyId"],
        secret=keys["SecretAccessKey"],
        aws_session_token=keys["SessionToken"],
    ).create_role(RoleName="elsewhere", AssumeRolePolicyDocument="{}")
    owner = (installed.sandbox.credentials).read_text()
    installed.sandbox.use_keys(keys["AccessKeyId"], keys["SecretAccessKey"], keys["SessionToken"])
    try:
        done = status(installed, api)
        assert done.code == 1, done.output
        assert "no state bucket relay-tfstate" in done.output
        assert f"account {OTHER}" in done.output
        squat = bucket.name_for(OTHER, REGION, "relay")
        moto.client("s3").create_bucket(
            Bucket=squat, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        done = status(installed, api)
        assert done.code == 1, done.output
        assert f"The state bucket name {squat} is taken" in done.output
        assert "not in this account" in done.output
        changed_nothing(installed, api)
    finally:
        installed.sandbox.credentials.write_text(owner)
        moto.client("s3").delete_bucket(Bucket=bucket.name_for(OTHER, REGION, "relay"))


def test_a_bucket_of_the_right_name_in_another_region_is_refused(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    s3 = installed.moto.client("s3", region_name="us-east-1")
    name = bucket.name_for(ACCOUNT, REGION, "alt")
    s3.create_bucket(Bucket=name)
    s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_encryption(
        Bucket=name,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_public_access_block(
        Bucket=name, PublicAccessBlockConfiguration=dict.fromkeys(bucket.PUBLIC_BLOCK, True)
    )
    try:
        done = status(installed, api, [*READ_ARGS, "--name-prefix", "alt"])
        assert done.code == 1, done.output
        assert f"the bucket {name} is in us-east-1, not in {REGION}" in done.output
        changed_nothing(installed, api)
    finally:
        s3.delete_bucket(Bucket=name)


def test_settings_that_another_program_wrote_are_refused(installed: Installed, api: Api) -> None:
    with altered(
        installed, settings.KEY, '"created_by": "relay-cloud"', '"created_by": "terraform"'
    ):
        refused(installed, api, "say terraform")


def test_settings_for_another_prefix_are_refused(installed: Installed, api: Api) -> None:
    with altered(installed, settings.KEY, '"name_prefix": "relay"', '"name_prefix": "other"'):
        refused(installed, api, "prefix other")


def test_a_state_copied_from_another_account_is_refused(installed: Installed, api: Api) -> None:
    with altered(installed, settings.STATE_KEY, ACCOUNT, OTHER):
        refused(installed, api, f"was made in {OTHER}")


def test_a_state_that_names_only_one_other_account_in_its_record_is_refused(
    installed: Installed, api: Api
) -> None:
    with altered(
        installed, settings.STATE_KEY, f'"account_id":"{ACCOUNT}"', f'"account_id":"{OTHER}"'
    ):
        refused(installed, api, f"made in {ACCOUNT}, {OTHER}, not only in {ACCOUNT}")


def test_a_state_copied_from_another_region_is_refused(installed: Installed, api: Api) -> None:
    with altered(installed, settings.STATE_KEY, f":{REGION}:", ":eu-west-1:"):
        refused(installed, api, "copied from another region")


def test_a_state_made_for_another_prefix_is_refused(installed: Installed, api: Api) -> None:
    with altered(installed, settings.STATE_KEY, "relay-main", "other-main"):
        refused(installed, api, "not named for the prefix relay")


def test_a_resource_with_the_right_name_that_the_state_does_not_record_is_refused(
    installed: Installed, api: Api
) -> None:
    pools = installed.moto.client("cognito-idp")
    made = pools.create_user_pool(PoolName="relay-owner")["UserPool"]["Id"]
    try:
        refused(installed, api, f"the user pool relay-owner ({made}) is in account")
    finally:
        pools.delete_user_pool(UserPoolId=made)


def test_a_half_done_removal_is_said_and_nothing_else_is(installed: Installed, api: Api) -> None:
    complete(installed, api)
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=b"{}")
    try:
        done = status(installed, api)
        written = installed.moto.writes()
    finally:
        s3.delete_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY)
    assert done.code == 3, done.output
    assert done.output.strip() == "A removal of this install is half done."
    assert written == []


def test_the_checkout_and_the_home_are_not_touched(installed: Installed, api: Api) -> None:
    complete(installed, api)
    home = installed.sandbox.home
    before = {p.relative_to(home) for p in Path(home).rglob("*")}
    assert status(installed, api).code == 0
    after = {p.relative_to(home) for p in Path(home).rglob("*")}
    assert after - before <= {Path(".relay/auth/.lock")}, after - before
    assert before <= after

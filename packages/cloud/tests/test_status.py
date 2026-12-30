"""`status` against an install that the real `up` made in the stand-in, with the real command.

It must change nothing: every call that reaches the stand-in is logged by the server, and a test
fails if any of them could write. Nothing here reads a secret either, which the log shows by the
parameter calls it holds."""

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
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
from relay_cloud.status import REMOVAL
from relay_domain.lifecycle import HostUpdate, Sleep
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import PARTITION, SORT_KEY, DynamoLifecycle
from stand_in_world import (
    ACCOUNT,
    WORKER_KEY,
    Moto,
    Result,
    is_write,
    run_without_terminal,
)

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
    api.reset()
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
    api.worker = {"state": "working", "since": two_hours.isoformat()}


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
    assert f"Awake and working since {since:%H:%M} UTC" in out
    assert "disagree" not in out
    assert "The machine is running. Last heard from" in out
    assert "It's a t4g.large (2 vCPU, 8 GB) with a 64 GB data volume." in out
    assert (
        f"API 0.14.2. The newest release is 0.15.0. Every function and the worker's release at "
        f"{release['Value'][:12]}, level with main."
    ) in out
    assert installed.output("dashboard_url") in out
    assert "owner@example.com has confirmed the notice emails." in out
    assert "owner@example.com has confirmed the alarm emails." in out
    assert "An App is stored: its id and key are in Parameter Store." in out
    assert "Allowed repositories: sean-reid/relay, sean-reid/site." in out
    assert "$1.20 of $5.00 model spend this month ($0.40 held for work in progress)." in out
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
        body = json.loads(call["body"]) if call["body"] else {}
        assert not body.get("WithDecryption"), call
        if call["action"] == "ssm:GetParameter":
            assert not str(body.get("Name", "")).startswith("/relay/secrets/"), call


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
    assert "Awake and working since" in done.output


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
    squat = bucket.name_for(OTHER, REGION, "relay")
    with installed.in_account(OTHER):
        done = status(installed, api)
        assert done.code == 1, done.output
        assert "no state bucket relay-tfstate" in done.output
        assert f"account {OTHER}" in done.output
        installed.moto.client("s3").create_bucket(
            Bucket=squat, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        try:
            done = status(installed, api)
            assert done.code == 1, done.output
            assert f"The state bucket name {squat} is taken" in done.output
            assert "not in this account" in done.output
            changed_nothing(installed, api)
        finally:
            installed.moto.client("s3").delete_bucket(Bucket=squat)


def test_a_bucket_of_the_right_name_in_another_region_is_refused(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    name = installed.make_state_bucket("alt", "us-east-1")
    try:
        done = status(installed, api, [*READ_ARGS, "--name-prefix", "alt"])
        assert done.code == 1, done.output
        assert f"the bucket {name} is in us-east-1, not in {REGION}" in done.output
        changed_nothing(installed, api)
    finally:
        installed.moto.client("s3").delete_bucket(Bucket=name)


def test_settings_that_another_program_wrote_are_refused(installed: Installed, api: Api) -> None:
    with installed.altered(
        settings.KEY, '"created_by": "relay-cloud"', '"created_by": "terraform"'
    ):
        refused(installed, api, "say terraform")


def test_settings_for_another_prefix_are_refused(installed: Installed, api: Api) -> None:
    with installed.altered(settings.KEY, '"name_prefix": "relay"', '"name_prefix": "other"'):
        refused(installed, api, "prefix other")


def test_a_state_copied_from_another_account_is_refused(installed: Installed, api: Api) -> None:
    with installed.altered(settings.STATE_KEY, ACCOUNT, OTHER):
        refused(installed, api, f"was made in {OTHER}")


def test_a_state_that_names_only_one_other_account_in_its_record_is_refused(
    installed: Installed, api: Api
) -> None:
    with installed.altered(
        settings.STATE_KEY, f'"account_id":"{ACCOUNT}"', f'"account_id":"{OTHER}"'
    ):
        refused(installed, api, f"made in {ACCOUNT}, {OTHER}, not only in {ACCOUNT}")


def test_a_state_copied_from_another_region_is_refused(installed: Installed, api: Api) -> None:
    with installed.altered(settings.STATE_KEY, f":{REGION}:", ":eu-west-1:"):
        refused(installed, api, "copied from another region")


def test_a_state_made_for_another_prefix_is_refused(installed: Installed, api: Api) -> None:
    with installed.altered(settings.STATE_KEY, "relay-main", "other-main"):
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
    assert done.output.strip() == f"{REMOVAL} Run `uv run relay-cloud down` to finish it."
    assert written == []


def test_the_checkout_and_the_home_are_not_touched(installed: Installed, api: Api) -> None:
    complete(installed, api)
    home = installed.sandbox.home
    before = {p.relative_to(home) for p in Path(home).rglob("*")}
    assert status(installed, api).code == 0
    after = {p.relative_to(home) for p in Path(home).rglob("*")}
    assert after - before <= {Path(".relay/auth/.lock")}, after - before
    assert before <= after


def test_parameters_that_name_another_install_are_not_read_as_this_ones(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    ssm = installed.moto.client("ssm")
    name = "/relay/config/table_name"
    real = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    ssm.put_parameter(Name=name, Value="other-main", Type="String", Overwrite=True)
    try:
        done = status(installed, api)
    finally:
        ssm.put_parameter(Name=name, Value=real, Type="String", Overwrite=True)
    assert done.code == 3, done.output
    assert "Couldn't read the worker's release" in done.output
    assert "Couldn't check Parameter Store" in done.output
    assert "Allowed repositories" not in done.output
    assert "sean-reid/relay" not in done.output


def test_an_api_and_ec2_that_disagree_are_both_quoted_and_the_screen_is_not_healthy(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    ec2 = installed.moto.client("ec2")
    machine = installed.output("worker_instance_id")
    api.worker = {
        "state": "asleep",
        "since": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        "reason": "idle",
    }
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "The API says the worker is asleep, and EC2 says the machine is running." in done.output
    ec2.stop_instances(InstanceIds=[machine])
    api.worker = {"state": "working", "since": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}
    try:
        done = status(installed, api)
    finally:
        ec2.start_instances(InstanceIds=[machine])
    assert done.code == 3, done.output
    assert "The API says the worker is awake and working, and EC2 says the machine is stopped." in (
        done.output
    )


def test_a_machine_that_started_again_is_not_credited_with_a_beat_from_before(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    moto, ec2 = installed.moto, installed.moto.client("ec2")
    machine = installed.output("worker_instance_id")
    ec2.stop_instances(InstanceIds=[machine])
    ec2.start_instances(InstanceIds=[machine])
    done = status(installed, api)
    assert "It has not been heard from since it last started." in done.output
    assert "Last heard from" not in done.output
    moto.beats = True
    moto.forget_calls()
    ec2.stop_instances(InstanceIds=[machine])
    ec2.start_instances(InstanceIds=[machine])
    deadline = time.monotonic() + 20
    while not any(c["key"] == WORKER_KEY for c in moto.calls()) and time.monotonic() < deadline:
        time.sleep(0.3)
    moto.beats = False
    time.sleep(1)
    assert any(is_write(c) and c["key"] == WORKER_KEY for c in moto.calls())
    assert not [c for c in moto.writes() if c["key"] == WORKER_KEY]


def test_a_machine_ec2_does_not_know_is_gone_and_a_missing_table_is_not_queried(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    machine = installed.output("worker_instance_id")
    with installed.altered(
        settings.STATE_KEY,
        f'"value":"{machine}"',
        '"value":"i-0123456789abcdef0"',
        once=True,
    ):
        done = status(installed, api)
    assert done.code == 3, done.output
    assert "The machine is gone: EC2 no longer knows it." in done.output
    assert "try again" not in done.output
    with installed.altered(
        settings.STATE_KEY,
        '"table_name":{"value":"relay-main"',
        '"table_name":{"value":null',
    ):
        done = status(installed, api)
    assert done.code == 3, done.output
    assert "the platform state records no table name" in done.output


def test_an_install_from_before_the_worker_says_it_has_no_machine(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    machine = installed.output("worker_instance_id")
    with installed.altered(
        settings.STATE_KEY,
        f'"worker_instance_id":{{"value":"{machine}"',
        '"worker_instance_id":{"value":null',
    ):
        done = status(installed, api)
    assert done.code == 3, done.output
    assert "This install has no worker machine." in done.output


def test_a_stored_login_for_another_deployment_is_not_used(installed: Installed, api: Api) -> None:
    complete(installed, api)
    installed.sign_out()
    installed.sign_in(client="someoneelsesclient")
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "uv run agentctl login" in done.output
    assert {path for _, path, _ in api.asked} == {"/health"}


def test_a_login_the_api_refuses_is_a_missing_one(installed: Installed, api: Api) -> None:
    complete(installed, api)
    api.refuse["/worker"] = 401
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "the API did not accept the stored sign-in" in done.output
    assert "uv run agentctl login" in done.output


def test_an_expired_login_is_refreshed_through_this_installs_own_provider(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    installed.sign_in(lifetime=-60, refresh=True)
    with installed.altered(settings.STATE_KEY, installed.output("auth_url"), api.url):
        done = status(installed, api)
    assert done.code == 3, done.output
    assert ("POST", "/oauth2/token") in [(m, p) for m, p, _ in api.asked]
    assert "/worker" not in [p for _, p, _ in api.asked]
    assert "uv run agentctl login" in done.output


@pytest.mark.parametrize(
    ("worker", "budget"),
    [
        ({"state": "dancing"}, {"settled_usd": "1.00"}),
        ({"state": "asleep", "since": "yesterday", "reason": "idle"}, {"settled_usd": "1.00"}),
        ({"state": "working", "since": "2026-12-07T10:00:00Z"}, {"settled_usd": "<b>1</b>"}),
        ({"state": "working", "since": "2026-12-07T10:00:00Z"}, ["not", "a", "dict"]),
        (
            {"state": "working", "since": "2026-12-07T10:00:00Z"},
            {"settled_usd": "1.00", "unusable": "x"},
        ),
    ],
)
def test_an_odd_answer_from_the_api_is_one_unread_line_and_not_a_lost_screen(
    installed: Installed, api: Api, worker: object, budget: object
) -> None:
    complete(installed, api)
    api.worker, api.budget = worker, budget  # type: ignore[assignment]
    done = status(installed, api)
    assert done.code == 3, done.output
    assert "relay in account" in done.output
    assert "Checked at" in done.output
    assert "shape I don't know" in done.output


def test_a_version_that_is_too_large_or_not_a_version_is_not_printed(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    api.version = "x" * 200_000
    try:
        done = status(installed, api)
    finally:
        api.version = "0.14.2"
    assert done.code == 3, done.output
    assert "xxxx" not in done.output
    assert "Couldn't read the API's version" in done.output


def test_a_dead_connection_to_the_api_skips_the_spend(installed: Installed, api: Api) -> None:
    complete(installed, api)
    api.drop.add("/worker")
    try:
        done = status(installed, api)
    finally:
        api.drop.clear()
    assert done.code == 3, done.output
    assert "/budget" not in [p for _, p, _ in api.asked]
    assert "Couldn't read this month's spend" in done.output


@pytest.mark.parametrize("code", [403, 429])
def test_githubs_hourly_limit_is_named(
    installed: Installed, api: Api, github: GitHub, code: int
) -> None:
    complete(installed, api)
    github.newest = code
    release = installed.moto.client("ssm").get_parameter(Name="/relay/host/release")["Parameter"]
    github.answers[release["Value"]] = code
    try:
        done = status(installed, api)
    finally:
        github.answers.clear()
        github.newest = "v0.15.0"
    assert done.code == 3, done.output
    assert done.output.count("GitHub's hourly limit for requests without a sign-in is used up") == 2


def test_a_failed_image_build_for_the_release_in_force_is_said_and_a_stale_one_is_not(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    ssm = installed.moto.client("ssm")
    name = "/relay/images/build-failed"
    release = ssm.get_parameter(Name="/relay/host/release")["Parameter"]["Value"]
    failure = {"tag": "", "release": release, "failed": "build relay-images:abc failed"}
    try:
        ssm.put_parameter(Name=name, Value=json.dumps(failure), Type="String", Overwrite=True)
        done = status(installed, api)
        assert done.code == 3, done.output
        assert "The last image build failed at " in done.output
        assert "build relay-images:abc failed. The worker gets no images" in done.output
        failure["release"] = "f" * 40
        ssm.put_parameter(Name=name, Value=json.dumps(failure), Type="String", Overwrite=True)
        assert "image build" not in status(installed, api).output
    finally:
        ssm.delete_parameter(Name=name)


def test_the_release_is_asked_for_by_its_quoted_name(
    installed: Installed, api: Api, github: GitHub
) -> None:
    complete(installed, api)
    release = installed.moto.client("ssm").get_parameter(Name="/relay/host/release")["Parameter"]
    assert status(installed, api).code == 0
    assert any(path.endswith(f"main...{release['Value']}?per_page=1") for path, _ in github.asked)


def test_a_profile_that_is_denied_is_one_i_could_not_read_and_the_exit_is_1(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    for action, said in (
        ("sts:GetCallerIdentity", "AWS did not accept this profile (AccessDenied)"),
        ("dynamodb:DescribeTable", "DynamoDB answered AccessDeniedException"),
    ):
        installed.moto.deny(action)
        try:
            done = status(installed, api)
        finally:
            installed.moto.allow(action)
        assert done.code == 1, done.output
        assert said in done.output
        assert "relay in account" not in done.output
        changed_nothing(installed, api)


def test_a_distribution_the_state_does_not_record_is_said_so(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    dist = installed.output("dashboard_distribution_id")
    with installed.altered(
        settings.STATE_KEY,
        f'"dashboard_distribution_id":{{"value":"{dist}"',
        '"dashboard_distribution_id":{"value":null',
    ):
        done = status(installed, api)
    assert done.code == 3, done.output
    assert "The state doesn't record a distribution id." in done.output


def test_a_state_emptied_by_a_finished_removal_is_said_so_and_exits_1(
    installed: Installed, api: Api
) -> None:
    """An install of its own prefix whose platform was removed: the bucket and settings are
    there, the state holds no resource, and the account holds nothing under its names."""
    complete(installed, api)
    s3 = installed.moto.client("s3")
    name = installed.make_state_bucket("gone")
    stored = json.loads(s3.get_object(Bucket=STATE_BUCKET, Key=settings.KEY)["Body"].read())
    s3.put_object(
        Bucket=name, Key=settings.KEY, Body=json.dumps({**stored, "name_prefix": "gone"}).encode()
    )
    emptied: dict[str, object] = installed.state() | {"resources": [], "outputs": {}}
    s3.put_object(Bucket=name, Key=settings.STATE_KEY, Body=json.dumps(emptied).encode())
    try:
        done = status(installed, api, [*READ_ARGS, "--name-prefix", "gone"])
    finally:
        for found in s3.list_object_versions(Bucket=name).get("Versions", []):
            s3.delete_object(Bucket=name, Key=found["Key"], VersionId=found["VersionId"])
        s3.delete_bucket(Bucket=name)
    assert done.code == 1, done.output
    assert "Nothing of relay is left in the platform's state." in done.output
    assert "relay in account" not in done.output


def test_an_install_made_without_a_worker_is_healthy_and_says_no_worker_was_set_up(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    machine = installed.output("worker_instance_id")
    with (
        installed.altered(settings.KEY, '"worker_enabled": true', '"worker_enabled": false'),
        installed.altered(
            settings.STATE_KEY,
            f'"worker_instance_id":{{"value":"{machine}"',
            '"worker_instance_id":{"value":null',
        ),
        installed.altered(settings.STATE_KEY, '"type":"aws_instance"', '"type":"aws_box"'),
    ):
        done = status(installed, api)
    assert done.code == 0, done.output
    assert "Worker      No worker was set up." in done.output
    assert "Worker is set to release" not in done.output
    assert "/worker" not in [p for _, p, _ in api.asked]


def test_a_worker_whose_loop_ran_another_release_is_told_apart_by_its_last_start(
    installed: Installed, api: Api
) -> None:
    complete(installed, api)
    ssm, ec2 = installed.moto.client("ssm"), installed.moto.client("ec2")
    name = "/relay/host/release"
    release = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    machine = installed.output("worker_instance_id")
    table = installed.output("table_name")
    dynamodb = installed.moto.client("dynamodb")
    old = "0639bc59afee0639bc59afee0639bc59afee0639"
    store = DynamoLifecycle(DynamoRecords(table, dynamodb))

    def slept() -> None:
        at = datetime.now(UTC)
        sleep = Sleep(
            slept_at=at,
            wake_at=None,
            cutover_at=at,
            parked=(),
            release=old,
            limit_usd=Decimal("5"),
            status=10,
            host_update=HostUpdate.OK,
        )
        store.sleep(sleep, at)

    def launched() -> datetime:
        found = ec2.describe_instances(InstanceIds=[machine])["Reservations"][0]["Instances"][0]
        return datetime.fromisoformat(str(found["LaunchTime"]))

    try:
        time.sleep(1.2)
        ssm.put_parameter(Name=name, Value=release, Type="String", Overwrite=True)
        slept()
        waiting = status(installed, api)
        assert (
            f"The worker last ran {old[:12]}. It takes {release[:12]} at its next start."
            in waiting.output
        )
        assert waiting.code == 0, waiting.output
        before = launched()
        time.sleep(1.2)
        ec2.stop_instances(InstanceIds=[machine])
        ec2.start_instances(InstanceIds=[machine])
        assert launched() > before
        time.sleep(1.2)
        slept()
        failed = status(installed, api)
        assert (
            f"The worker still ran {old[:12]} the last time it was on, so its update failed. "
            "It tries again at each start."
        ) in failed.output
        assert failed.code == 3, failed.output
    finally:
        dynamodb.delete_item(TableName=table, Key={"pk": {"S": PARTITION}, "sk": {"S": SORT_KEY}})

"""The worker's parts one at a time, against the stand-in server and a GitHub stand-in that
answers as GitHub does, never against a fake of our own code."""

import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from github_stand_in import GitHub

from aws_sandbox import REGION, Sandbox
from relay_cloud import beat, limits, provider_key, release, steps, worker_screen
from relay_cloud.aws import Connection
from relay_cloud.checkout import find
from relay_cloud.errors import CloudError
from relay_cloud.plans import summarize
from relay_cloud.prices import Worker
from relay_cloud.screen import Facts, render
from relay_cloud.standin import StandIn
from relay_domain.lifecycle import Beat
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from stand_in_world import Moto

SHA = "0123456789abcdef0123456789abcdef01234567"
KEY = "sk-test-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def github() -> Iterator[GitHub]:
    server = GitHub()
    yield server
    server.stop()


def test_a_commit_on_main_is_accepted_and_no_credentials_are_sent(github: GitHub) -> None:
    for status in ("identical", "behind"):
        github.answers[SHA] = status
        release.require_on_main(SHA, github.endpoint)
    path, headers = github.asked[-1]
    assert path == f"/repos/sean-reid/relay/compare/main...{SHA}"
    assert "authorization" not in headers


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ("ahead", r"not on sean-reid/relay main \(GitHub says it is ahead\)"),
        ("diverged", r"not on sean-reid/relay main \(GitHub says it is diverged\)"),
        (None, r"not on github\.com/sean-reid/relay at all"),
    ],
)
def test_a_commit_that_is_not_on_main_is_refused_with_what_to_do(
    github: GitHub, answer: str | None, words: str
) -> None:
    github.answers[SHA] = answer
    with pytest.raises(CloudError, match=words) as raised:
        release.require_on_main(SHA, github.endpoint)
    assert "I changed nothing" in str(raised.value)
    assert "check out a commit that is on main" in str(raised.value)


def test_a_github_that_cannot_say_stops_the_run_rather_than_guessing(github: GitHub) -> None:
    github.answers[SHA] = 403
    with pytest.raises(CloudError, match=r"answered 403.*can't tell"):
        release.require_on_main(SHA, github.endpoint)
    github.stop()
    with pytest.raises(CloudError, match="couldn't reach GitHub"):
        release.require_on_main(SHA, github.endpoint)


def test_the_release_is_the_commit_the_checkout_is_at() -> None:
    root = find()
    expected = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert release.head(root, {}) == expected


def connection(moto: Moto) -> Connection:
    return Connection("stand-in", REGION, StandIn(moto.endpoint))


def test_the_first_zone_that_offers_the_type_is_chosen(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    moto.set_quota(default=5)
    placed = limits.check(connection(moto), "t4g.large")
    assert (placed.zone, placed.vcpus, placed.in_use) == ("us-west-2a", 2, 0)


def test_a_zone_that_no_longer_offers_the_type_is_refused(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    moto.set_quota(default=5)
    with pytest.raises(
        CloudError, match=r"already in us-west-2z, which does not offer t4g.large.*cannot move"
    ):
        limits.check(connection(moto), "t4g.large", kept_zone="us-west-2z")


def test_a_quota_with_no_room_is_refused_and_the_applied_value_beats_the_default(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    moto.set_quota(default=1)
    with pytest.raises(CloudError, match=r"quota .* is 1\S* vCPUs .* needs 2.*Service Quotas"):
        limits.check(connection(moto), "t4g.large")
    moto.set_quota(default=1, applied=8)
    assert limits.check(connection(moto), "t4g.large").quota == 8


def test_vcpus_already_running_count_against_the_quota(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    moto.set_quota(default=3)
    ec2 = moto.client("ec2")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    ec2.run_instances(ImageId=image, InstanceType="t4g.large", MinCount=1, MaxCount=1)
    with pytest.raises(CloudError, match=r"with 2 in use"):
        limits.check(connection(moto), "t4g.large")


def test_a_permission_that_is_missing_is_named_and_nothing_goes_on(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    real = Connection.client

    def refusing(self: Connection, service: str) -> Any:
        client = real(self, service)
        if service == "service-quotas":

            def deny(**_: Any) -> Any:
                raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetServiceQuota")

            client.get_service_quota = deny
        return client

    monkeypatch.setattr(Connection, "client", refusing)
    with pytest.raises(CloudError, match=r"couldn't check the vCPU quota.*AccessDeniedException"):
        limits.check(connection(moto), "t4g.large")


def ssm_of(moto: Moto) -> Any:
    return moto.client("ssm")


def stored(moto: Moto) -> dict[str, Any]:
    return dict(
        ssm_of(moto).get_parameter(Name=provider_key.PARAMETER, WithDecryption=True)["Parameter"]
    )


def test_a_key_from_a_named_variable_is_stored_encrypted_at_the_expected_name(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    secret, there = provider_key.obtain(
        ssm_of(moto), variable="MY_KEY", replace=False, environ={"MY_KEY": f" {KEY}\n"}
    )
    assert secret is not None
    assert not there
    assert KEY not in repr(secret) + str(secret)
    provider_key.store(ssm_of(moto), secret, replace=False)
    found = stored(moto)
    assert (found["Type"], found["Value"]) == ("SecureString", KEY)


def test_a_key_that_is_there_is_kept_and_never_asked_for_unless_replacing(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ssm_of(moto).put_parameter(Name=provider_key.PARAMETER, Value="old" * 10, Type="SecureString")
    kept = provider_key.obtain(ssm_of(moto), variable="MY_KEY", replace=False, environ={})
    assert kept == (None, True)
    new, there = provider_key.obtain(
        ssm_of(moto), variable="MY_KEY", replace=True, environ={"MY_KEY": KEY}
    )
    assert new is not None
    assert there
    provider_key.store(ssm_of(moto), new, replace=True)
    assert stored(moto)["Value"] == KEY


def test_a_key_that_appeared_since_the_look_is_not_overwritten(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    ssm_of(moto).put_parameter(Name=provider_key.PARAMETER, Value="old" * 10, Type="SecureString")
    provider_key.store(ssm_of(moto), provider_key.Secret(KEY), replace=False)
    assert stored(moto)["Value"] == "old" * 10


@pytest.mark.parametrize("bad", ["", "short", "has a space in it, 20+ characters", "x" * 600])
def test_a_key_of_the_wrong_shape_is_refused_without_repeating_it(
    world: tuple[Moto, Sandbox], bad: str
) -> None:
    moto, _ = world
    with pytest.raises(CloudError, match=r"not set|not the shape") as raised:
        provider_key.obtain(ssm_of(moto), variable="K", replace=False, environ={"K": bad})
    assert bad.strip() == "" or bad not in str(raised.value)


def test_with_no_terminal_and_no_variable_a_missing_key_is_asked_for_by_flag(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    with pytest.raises(CloudError, match="--provider-key-env"):
        provider_key.obtain(ssm_of(moto), variable=None, replace=False, environ={})


def test_an_error_from_parameter_store_does_not_carry_the_key(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    client = ssm_of(moto)

    def fail(**options: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": str(options)}}, "x"
        )

    client.put_parameter = fail
    with pytest.raises(CloudError) as raised:
        provider_key.store(client, provider_key.Secret(KEY), replace=False)
    assert KEY not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_the_variable_that_holds_the_key_is_not_passed_to_any_child_process() -> None:
    environ = {"MY_KEY": KEY, "PATH": "/usr/bin"}
    assert steps.without_variable(environ, "MY_KEY") == {"PATH": "/usr/bin"}
    assert steps.without_variable(environ, None) == environ


def beating_table(moto: Moto) -> tuple[str, Any]:
    dynamodb = moto.client("dynamodb")
    dynamodb.create_table(
        TableName="relay-main",
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
    )
    return "relay-main", dynamodb


def write_beat(dynamodb: Any, table: str, at: datetime) -> None:
    store = DynamoLifecycle(DynamoRecords(table, dynamodb))
    store.beat(Beat(at=at, host="i-0123456789abcdef0", started_at=at, cycle=0))


def machine(moto: Moto) -> str:
    ec2 = moto.client("ec2")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    made = ec2.run_instances(ImageId=image, InstanceType="t4g.large", MinCount=1, MaxCount=1)
    return str(made["Instances"][0]["InstanceId"])


def test_the_wait_ends_at_the_first_beat_written_after_the_machine_started(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    table, dynamodb = beating_table(moto)
    instance = machine(moto)
    lines: list[str] = []
    started = datetime.now(UTC)
    write_beat(dynamodb, table, started - timedelta(days=1))
    sleeps = 0

    def sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            write_beat(dynamodb, table, datetime.now(UTC))

    at = beat.wait(connection(moto), table, instance, lines.append, seconds=60, poll=0, sleep=sleep)
    assert at > started
    assert sleeps == 2
    assert any("running; no beat yet" in line for line in lines)


def test_a_machine_that_stopped_without_ever_beating_is_a_failed_first_boot(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    table, _ = beating_table(moto)
    instance = machine(moto)
    moto.client("ec2").stop_instances(InstanceIds=[instance])
    with pytest.raises(CloudError) as raised:
        beat.wait(connection(moto), table, instance, print, seconds=60, poll=0)
    text = str(raised.value)
    assert f"{instance} is stopped and has never beaten" in text
    assert "powers the machine off 45 minutes after it starts" in text
    assert f"aws ec2 get-console-output --instance-id {instance} --latest" in text
    assert "--profile stand-in --region us-west-2" in text
    assert "Do not submit work" in text


def test_a_running_machine_that_stays_silent_is_reported_when_the_wait_ends(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    table, _ = beating_table(moto)
    instance = machine(moto)
    started = time.monotonic()
    with pytest.raises(CloudError, match="running but has not beaten in 0 minutes") as raised:
        beat.wait(connection(moto), table, instance, print, seconds=1, poll=0.2)
    assert time.monotonic() - started < 10
    assert "aws ssm start-session" in str(raised.value)
    assert "journalctl -u relay-fetch-secrets -u relay-worker -u relay-beat" in str(raised.value)


def facts(region: str, kept: bool = False, key: str = worker_screen.KEY_STORE) -> Facts:
    plan = summarize(
        {
            "resource_changes": [
                {
                    "address": f"aws_cloudwatch_metric_alarm.{n}",
                    "type": "aws_cloudwatch_metric_alarm",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                }
                for n in "ab"
            ]
            + [
                {
                    "address": "aws_instance.worker[0]",
                    "type": "aws_instance",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                },
                {
                    "address": "aws_budgets_budget.worker[0]",
                    "type": "aws_budgets_budget",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                },
            ]
        }
    )
    return Facts(
        account="123456789012",
        region=region,
        profile=None,
        caller="arn:aws:iam::123456789012:user/me",
        prefix="relay",
        email="owner@example.com",
        month_limit="5",
        state_bucket="relay-tfstate-x",
        bucket_plan=None,
        plan=plan,
        dashboard_files=0,
        user_missing=False,
        worker=worker_screen.WorkerFacts(
            Worker(SHA, f"{region}a"), kept, "f" * 40, key, vcpu_quota=None
        ),
    )


def test_the_screen_prices_the_worker_awake_and_stopped_and_dates_the_prices() -> None:
    text = render(facts("us-west-2"))
    assert "$0.0722 an hour ($0.0672 for the t4g.large, $0.005 for its public IPv4" in text
    assert "or $52.71 for a month it never slept" in text
    assert "$5.76 a month for the disks (64 GB data and 8 GB root, gp3 at $0.08 a GB-month)" in text
    assert "CloudWatch alarms: 2 at $0.10 a month, $0.20." in text
    assert "AWS list prices for us-west-2, as of 3 December 2026." in text
    assert "can differ" not in text


def test_another_region_is_told_the_prices_are_for_us_west_2() -> None:
    text = render(facts("eu-west-1"))
    assert "This install is in eu-west-1, where they can differ; these are for us-west-2." in text


def test_the_screen_says_when_it_starts_what_limits_spend_and_what_the_budget_covers() -> None:
    text = render(facts("us-west-2"))
    assert "it starts when a run needs it, from a check every 5 minutes and when you submit" in text
    assert "powers itself off after about 10 minutes with nothing to do" in text
    assert "Limit on model spend: $5 a month" in text
    assert "does not cover anything else that uses the same provider key" in text
    assert "AWS budget: $20 a month for the whole account, not only relay" in text
    assert "It stops nothing." in text
    assert "a t4g.large (2 vCPU, 8 GB) in us-west-2a, with a 64 GB data volume" in text
    assert f"release {SHA[:12]} of github.com/sean-reid/relay main" in text


def test_a_worker_that_is_there_keeps_its_release_and_the_screen_says_so() -> None:
    text = render(facts("us-west-2", kept=True, key=worker_screen.KEY_KEEP))
    assert "already there, a t4g.large" in text
    assert f"the release it runs ({SHA[:12]}) alone" in text
    assert (
        "This checkout is at ffffffffffff; updating a worker is not something `up` does yet" in text
    )
    assert "Provider key: the one already at /relay/secrets/provider-api-key stays." in text
    assert "I never read it." in text


def test_the_key_is_never_part_of_what_the_screen_says() -> None:
    for mode in (worker_screen.KEY_STORE, worker_screen.KEY_REPLACE, worker_screen.KEY_KEEP):
        assert KEY not in render(facts("us-west-2", key=mode))


def test_the_screen_prices_cpu_credits_and_says_the_machine_starts_at_once() -> None:
    text = render(facts("us-west-2"))
    assert "CPU credits: a t4g runs in unlimited mode" in text
    assert "billed at $0.04 per vCPU-hour on top of the hourly price." in text
    assert "It starts right away, as soon as it is made, to set itself up" in text
    kept = render(facts("us-west-2", kept=True, key=worker_screen.KEY_KEEP))
    assert "It starts right away" not in kept


def test_replacing_the_key_says_a_running_worker_keeps_the_old_one() -> None:
    text = render(facts("us-west-2", key=worker_screen.KEY_REPLACE))
    assert "A worker that is running keeps the old key until it next starts." in text
    assert "keeps the old key" not in render(facts("us-west-2", key=worker_screen.KEY_STORE))

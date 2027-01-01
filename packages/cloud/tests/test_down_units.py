"""The parts of `down` one at a time: the plan check, the stub, the screen, and each step against
the stand-in, which models the table's and the pool's deletion protection and a bucket that is
not empty."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from help_plain import help_of

from aws_sandbox import Sandbox
from relay_cloud import (
    destroy_plan,
    down_params,
    down_read,
    down_screen,
    down_stack,
    emptying,
    halt,
    inventory,
    ownership,
    protections,
    removal,
    settings,
    stub,
)
from relay_cloud.aws import Connection
from relay_cloud.checkout import Checkout
from relay_cloud.down_read import Count, History
from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from stand_in_world import Moto

ACCOUNT = "123456789012"
AWS = 'provider["registry.opentofu.org/hashicorp/aws"]'


def state(
    *resources: tuple[str, str, str, dict[str, Any]], aliased: str = ""
) -> inventory.Inventory:
    """An inventory of (type, name, id, more attributes) resources."""
    return inventory.parse(
        json.dumps(
            {
                "resources": [
                    {
                        "mode": "managed",
                        "type": kind,
                        "name": name,
                        "provider": f"{AWS}.{aliased}" if aliased else AWS,
                        "instances": [{"attributes": {"id": ident, **more}}],
                    }
                    for kind, name, ident, more in resources
                ]
            }
        )
    )


def plan(*changes: tuple[str, str, str, list[str], str]) -> dict[str, Any]:
    """A plan with (address, type, id, actions, mode) changes."""
    return {
        "resource_changes": [
            {
                "address": address,
                "mode": mode,
                "type": kind,
                "change": {"actions": actions, "before": {"id": ident}},
            }
            for address, kind, ident, actions, mode in changes
        ]
    }


HELD = state(
    ("aws_dynamodb_table", "main", "relay-main", {}),
    ("aws_s3_bucket", "dashboard", "relay-dashboard-ab12cd34", {}),
)


def test_a_plan_of_only_recorded_deletions_is_accepted() -> None:
    shown = plan(
        ("aws_dynamodb_table.main", "aws_dynamodb_table", "relay-main", ["delete"], "managed"),
        (
            "aws_s3_bucket.dashboard",
            "aws_s3_bucket",
            "relay-dashboard-ab12cd34",
            ["delete"],
            "managed",
        ),
        ("data.aws_x.y", "aws_x", "z", ["read"], "data"),
        ("aws_s3_bucket.gone", "aws_s3_bucket", "q", ["no-op"], "managed"),
    )
    assert destroy_plan.require_only_recorded_deletions(shown, HELD) == 2
    assert destroy_plan.require_only_recorded_deletions({"resource_changes": []}, HELD) == 0


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            [
                (
                    "aws_dynamodb_table.main",
                    "aws_dynamodb_table",
                    "relay-main",
                    ["create"],
                    "managed",
                )
            ],
            "would create",
        ),
        (
            [
                (
                    "aws_dynamodb_table.main",
                    "aws_dynamodb_table",
                    "relay-main",
                    ["delete", "create"],
                    "managed",
                )
            ],
            r"would delete\+create",
        ),
        (
            [
                (
                    "aws_dynamodb_table.main",
                    "aws_dynamodb_table",
                    "relay-main",
                    ["update"],
                    "managed",
                )
            ],
            "would update",
        ),
        (
            [
                (
                    "aws_dynamodb_table.main",
                    "aws_dynamodb_table",
                    "other-main",
                    ["delete"],
                    "managed",
                )
            ],
            "has an id the state does not record",
        ),
        (
            [
                (
                    "aws_dynamodb_table.second",
                    "aws_dynamodb_table",
                    "relay-main",
                    ["delete"],
                    "managed",
                )
            ],
            "aws_dynamodb_table.second is not in the state",
        ),
        (
            [("aws_s3_bucket.main", "aws_dynamodb_table", "relay-main", ["delete"], "managed")],
            "is not in the state",
        ),
        (
            [
                (
                    "aws_iam_openid_connect_provider.github",
                    "aws_iam_openid_connect_provider",
                    "arn",
                    ["delete"],
                    "managed",
                )
            ],
            "account-wide OIDC provider",
        ),
        (
            [("aws_route53_zone.z", "aws_route53_zone", "Z1", ["delete"], "managed")],
            "which the platform does not make",
        ),
    ],
)
def test_a_plan_that_is_anything_else_is_refused(
    changes: list[tuple[str, str, str, list[str], str]], message: str
) -> None:
    held = state(
        *(
            (kind, address.split(".")[1], "z", {})
            for address, kind, _, _, _ in changes
            if kind == "aws_route53_zone"
        ),
        ("aws_dynamodb_table", "main", "relay-main", {}),
    )
    with pytest.raises(CloudError, match=message):
        destroy_plan.require_only_recorded_deletions(plan(*changes), held)


def test_a_plan_is_refused_as_a_whole_and_the_others_are_named() -> None:
    shown = plan(
        ("aws_dynamodb_table.main", "aws_dynamodb_table", "relay-main", ["delete"], "managed"),
        (
            "aws_s3_bucket.dashboard",
            "aws_s3_bucket",
            "relay-dashboard-ab12cd34",
            ["update"],
            "managed",
        ),
    )
    with pytest.raises(CloudError, match=r"aws_s3_bucket.dashboard would update"):
        destroy_plan.require_only_recorded_deletions(shown, HELD)


def test_the_stub_has_a_backend_and_providers_and_no_resource(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[3]
    aliased = state(("aws_acm_certificate", "dashboard", "c", {}), aliased="us_east_1")
    text = stub.text(Checkout(root), aliased, ACCOUNT, "us-west-2", None)
    assert "resource " not in text
    assert 'backend "s3"' in text
    assert text.count('provider "aws"') == 2
    assert 'alias = "us_east_1"' in text
    assert 'region = "us-east-1"' in text
    assert 'region = "us-west-2"' in text
    assert text.count(f'allowed_account_ids = ["{ACCOUNT}"]') == 2
    versions = stub.provider_versions(Checkout(root))
    assert set(versions) == {"aws", "random"}
    for source, version in versions.values():
        assert source in text
        assert version in text
    directory = tmp_path / "stub"
    directory.mkdir()
    stub.write(directory, Checkout(root), aliased, ACCOUNT, "us-west-2", None)
    assert [p.name for p in directory.iterdir()] == ["main.tf"]


def test_the_stub_pins_the_stand_in_the_way_the_install_does() -> None:
    root = Path(__file__).resolve().parents[3]
    text = stub.text(Checkout(root), state(), ACCOUNT, "us-west-2", StandIn("http://127.0.0.1:1"))
    assert "skip_credentials_validation = true" in text


def test_an_alias_that_is_not_a_region_is_refused() -> None:
    with pytest.raises(CloudError, match="not a region name"):
        stub.regions(["whatever"], "us-west-2")


def screen(**changes: Any) -> str:
    found: dict[str, Any] = {
        "account": ACCOUNT,
        "region": "us-west-2",
        "profile": "personal",
        "from_environment": False,
        "prefix": "relay",
        "set_up": datetime(2026, 12, 7, tzinfo=UTC),
        "history": History(Count(41), Count(1208), Count(310_000_000)),
        "has_history": True,
        "disk_gb": 64,
        "users": 1,
        "counts": {
            "aws_cloudfront_distribution": 1,
            "aws_cognito_user_pool": 1,
            "aws_apigatewayv2_api": 1,
            "aws_cloudwatch_metric_alarm": 7,
            "aws_sns_topic": 2,
            "aws_cloudwatch_event_rule": 1,
            "aws_ssm_parameter": 12,
        },
        "worker": True,
        "awake": False,
        "resuming": None,
        "cancelled_on": None,
        "state_bucket": "relay-tfstate-ab12cd34ef56",
        "stored_keys": (
            "/relay/secrets/provider-api-key",
            "/relay/secrets/typesafe-api-key",
            "/relay/secrets/pushover-api-token",
        ),
    }
    return down_screen.render(down_screen.Facts(**{**found, **changes}))


KEYS = (
    "The keys relay uses in Parameter Store: the model provider key, the routing key and the "
    "Pushover keys"
)


def test_the_screen_says_what_goes_and_what_stays() -> None:
    assert screen() == "\n".join(
        [
            "Remove relay from AWS account 123456789012 (us-west-2)",
            "Profile: personal. Name prefix: relay. Set up by relay cloud up on 2026-12-07.",
            "",
            "This will delete, for good:",
            "  Your history: 41 runs, and 1,208 files (310 MB) in the evidence, inputs and "
            "reports buckets, and every earlier version of those files.",
            "  The worker machine and its 64 GB disk.",
            "  The dashboard, the login (1 user) and the control API.",
            "  The alarms, the email notices, the schedule that wakes the worker, and 12 settings.",
            f"  {KEYS}.",
            "  The files of this install under ~/.relay on this computer.",
            "  The state bucket relay-tfstate-ab12cd34ef56, last.",
            "",
            "Not removed:",
            "  The GitHub App on GitHub, if you made one. relay can't delete it.",
            "  Parameter Store's own key, which AWS keeps for free.",
            "  Your sign-in on this computer. Run `uv run relay logout`.",
            "  The plugin cache under ~/.relay/cloud/plugins, which every install here shares.",
            "",
            "This can't be undone.",
            "It takes up to 25 minutes, and you can run it again if it stops.",
            "",
        ]
    )


def test_an_awake_worker_says_the_run_in_progress_is_lost() -> None:
    assert "The worker is awake. It may be in the middle of a run, and that run is lost." in screen(
        awake=True
    )
    assert "I couldn't tell whether the worker is awake" in screen(awake=None)
    assert "is awake" not in screen(awake=False)


def test_a_count_that_hit_its_limit_says_more_than() -> None:
    text = screen(history=History(Count(1000, True), Count(1000, True), Count(5_000_000_000, True)))
    assert (
        "Your history: more than 1,000 runs, and more than 1,000 files (more than 5.0 GB)" in text
    )
    assert "I couldn't count it, and all of it goes." in screen(history=History(None, None, None))


def test_a_started_removal_and_unknowns_are_said() -> None:
    text = screen(resuming="2026-12-07T10:00:00+00:00", users=None, set_up=None, profile=None)
    assert (
        "A removal of this install began on 2026-12-07 and stopped. This run finishes it." in text
    )
    assert "the login (its users)" in text
    assert "Profile" not in text
    assert "\nName prefix: relay." in text
    assert "Set up by" not in text


def test_sizes_are_in_the_unit_that_reads_best() -> None:
    assert [down_screen.size(n) for n in (0, 999, 1000, 12_345, 310_000_000, 2_500_000_000)] == [
        "0 bytes",
        "999 bytes",
        "1.0 KB",
        "12 KB",
        "310 MB",
        "2.5 GB",
    ]


def connection(world: tuple[Moto, Sandbox]) -> Connection:
    moto, _ = world
    return Connection("stand-in", "us-west-2", StandIn(moto.endpoint))


def test_a_bounded_count_stops_at_its_limit(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    monkeypatch.setattr(down_read, "RUN_LIMIT", 2)
    monkeypatch.setattr(down_read, "FILE_LIMIT", 3)
    ddb = moto.client("dynamodb")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "gsi1pk", "AttributeType": "S"},
            {"AttributeName": "gsi1sk", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "gsi1",
                "KeySchema": [
                    {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                    {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    for number in range(5):
        ddb.put_item(
            TableName="relay-main",
            Item={
                "pk": {"S": f"RUN#{number}"},
                "sk": {"S": "RUN"},
                "gsi1pk": {"S": "RUNS"},
                "gsi1sk": {"S": str(number)},
            },
        )
    assert down_read.runs(ddb, "relay-main") == Count(2, True)
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="data", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    for number in range(5):
        s3.put_object(Bucket="data", Key=f"k{number}", Body=b"12345")
    assert down_read.files(s3, ["data"], ACCOUNT) == (Count(3, True), Count(15, True))
    assert down_read.files(s3, ["data", "missing"], ACCOUNT) == (Count(3, True), Count(15, True))


def test_emptying_takes_every_version_marker_and_unfinished_upload(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="data", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="data", VersioningConfiguration={"Status": "Enabled"})
    for number in range(3):
        s3.put_object(Bucket="data", Key="a", Body=str(number).encode())
    s3.put_object(Bucket="data", Key="b", Body=b"b")
    s3.delete_object(Bucket="data", Key="b")
    s3.create_multipart_upload(Bucket="data", Key="big")
    with pytest.raises(ClientError):
        s3.delete_bucket(Bucket="data")
    assert emptying.empty(s3, "data", ACCOUNT) == 5
    assert s3.list_object_versions(Bucket="data").get("Versions") is None
    assert s3.list_object_versions(Bucket="data").get("DeleteMarkers") is None
    assert s3.list_multipart_uploads(Bucket="data").get("Uploads") is None
    s3.delete_bucket(Bucket="data")
    assert emptying.empty(s3, "data", ACCOUNT) == 0


def test_emptying_pages_through_a_bucket_larger_than_one_batch(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    monkeypatch.setattr(emptying, "BATCH", 2)
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="data", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    for number in range(7):
        s3.put_object(Bucket="data", Key=f"k{number}", Body=b"x")
    assert emptying.empty(s3, "data", ACCOUNT) == 7
    assert s3.list_objects_v2(Bucket="data").get("Contents") is None


def test_the_table_and_the_pool_refuse_a_delete_until_their_protection_is_lifted(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ddb, cognito = moto.client("dynamodb"), moto.client("cognito-idp")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
        DeletionProtectionEnabled=True,
    )
    pool = cognito.create_user_pool(PoolName="relay-owner", DeletionProtection="ACTIVE")["UserPool"]
    held = state(
        ("aws_dynamodb_table", "main", "relay-main", {"name": "relay-main"}),
        ("aws_cognito_user_pool", "main", pool["Id"], {}),
    )
    with pytest.raises(ClientError):
        ddb.delete_table(TableName="relay-main")
    with pytest.raises(ClientError):
        cognito.delete_user_pool(UserPoolId=pool["Id"])
    lifted = protections.lift(ddb, cognito, held)
    assert lifted == ["the table relay-main", f"the user pool {pool['Id']}"]
    ddb.delete_table(TableName="relay-main")
    cognito.delete_user_pool(UserPoolId=pool["Id"])
    assert protections.lift(ddb, cognito, held) == []


def test_lifting_a_protection_touches_only_what_the_state_records(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ddb = moto.client("dynamodb")
    for name in ("relay-main", "relay-other"):
        ddb.create_table(
            TableName=name,
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
            DeletionProtectionEnabled=True,
        )
    held = state(("aws_dynamodb_table", "main", "relay-main", {"name": "relay-main"}))
    protections.lift(ddb, moto.client("cognito-idp"), held)
    protected = {
        name: ddb.describe_table(TableName=name)["Table"]["DeletionProtectionEnabled"]
        for name in ("relay-main", "relay-other")
    }
    assert protected == {"relay-main": False, "relay-other": True}


def test_the_schedule_is_turned_off_by_the_name_the_state_records(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    events = moto.client("events")
    for name in ("relay-lifecycle-schedule", "relay-other-schedule"):
        events.put_rule(Name=name, ScheduleExpression="rate(5 minutes)", State="ENABLED")
    held = state(
        (
            "aws_cloudwatch_event_rule",
            "lifecycle",
            "relay-lifecycle-schedule",
            {"name": "relay-lifecycle-schedule"},
        )
    )
    halt.disable_schedule(events, held)
    assert events.describe_rule(Name="relay-lifecycle-schedule")["State"] == "DISABLED"
    assert events.describe_rule(Name="relay-other-schedule")["State"] == "ENABLED"
    events.delete_rule(Name="relay-lifecycle-schedule")
    halt.disable_schedule(events, held)


def test_the_worker_is_stopped_and_waited_for_and_a_stopped_one_is_left_alone(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ec2 = moto.client("ec2")
    made = ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1)["Instances"][0]
    other = ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1)["Instances"][0]
    held = state(("aws_instance", "worker", made["InstanceId"], {}))
    assert down_read.awake(ec2, held) is True
    assert halt.stop_worker(ec2, held, poll=0.1) is True
    assert down_read.awake(ec2, held) is False
    assert halt.stop_worker(ec2, held, poll=0.1) is False
    states = {
        i["InstanceId"]: i["State"]["Name"]
        for r in ec2.describe_instances()["Reservations"]
        for i in r["Instances"]
    }
    assert states == {made["InstanceId"]: "stopped", other["InstanceId"]: "running"}
    assert (
        down_read.awake(ec2, state(("aws_instance", "worker", "i-0123456789abcdef0", {}))) is False
    )


def marker_inventory() -> inventory.Inventory:
    return state(("aws_dynamodb_table", "main", "relay-main", {}))


def state_bucket(moto: Moto) -> Any:
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="state", VersioningConfiguration={"Status": "Enabled"})
    return s3


def take(
    s3: Any, prefix: str = "relay", token: str = "first", shown: removal.Held | None = None
) -> tuple[removal.Held, bool]:
    return removal.take(s3, "state", ACCOUNT, "us-west-2", prefix, marker_inventory(), token, shown)


def test_the_marker_is_written_once_and_a_rerun_writes_nothing(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, wrote = take(s3)
    assert wrote
    moto.forget_calls()
    again, wrote = take(s3, token="second", shown=held)
    assert not wrote
    assert again.etag == held.etag
    assert moto.writes() == []
    found = removal.read(s3, "state", ACCOUNT)
    assert found is not None
    assert found.things == [["aws_dynamodb_table", "relay-main"]]
    assert (found.account, found.region, found.name_prefix) == (ACCOUNT, "us-west-2", "relay")
    with pytest.raises(CloudError, match="written for another install"):
        removal.require_same_install(found, ACCOUNT, "us-west-2", "other", "state")


def test_every_change_to_the_marker_names_the_etag_read_and_a_stale_one_is_refused(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    first = removal.claim(s3, "state", ACCOUNT, held, "first", deleting=False)
    assert first.marker.step == held.marker.step + 1
    with pytest.raises(removal.MarkerChanged):
        removal.claim(s3, "state", ACCOUNT, held, "second", deleting=False)
    with pytest.raises(removal.MarkerChanged):
        removal.cancel(s3, "state", ACCOUNT, held, "second")
    removal.remove(s3, "state", ACCOUNT, first)
    assert removal.read(s3, "state", ACCOUNT) is None
    with pytest.raises(removal.MarkerChanged):
        removal.claim(s3, "state", ACCOUNT, first, "first", deleting=False)


def test_of_a_claim_to_delete_and_a_cancel_exactly_one_lands(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    cancelled = removal.cancel(s3, "state", ACCOUNT, held, "cancel")
    assert cancelled.marker.cancelled_at
    with pytest.raises(removal.MarkerChanged):
        removal.claim(s3, "state", ACCOUNT, held, "first", deleting=True)
    found = removal.read(s3, "state", ACCOUNT)
    assert found is not None
    assert found.cancelled_at
    assert not found.deleting_since

    held, _ = take(s3, "relay", "third", shown=cancelled)
    started = removal.claim(s3, "state", ACCOUNT, held, "third", deleting=True)
    assert started.marker.deleting_since
    with pytest.raises(removal.MarkerChanged):
        removal.cancel(s3, "state", ACCOUNT, held, "cancel")


def test_a_new_removal_takes_over_a_cancelled_marker_with_a_conditional_write(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    cancelled = removal.cancel(s3, "state", ACCOUNT, held, "cancel")
    again, wrote = take(s3, token="new", shown=cancelled)
    assert wrote
    assert (again.marker.cancelled_at, again.marker.deleting_since) == ("", "")
    assert again.marker.token == "new"
    assert again.marker.step > held.marker.step
    stale = removal.read_held(s3, "state", ACCOUNT)
    assert stale == again


def test_a_removal_that_takes_over_a_cancelled_one_keeps_the_authenticator_it_saved(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    saved = {"pool": {"MfaConfiguration": "ON"}}
    held = removal.write(s3, "state", ACCOUNT, held, replace(held.marker, authenticator=saved))
    cancelled = removal.cancel(s3, "state", ACCOUNT, held, "cancel")
    again, _ = take(s3, token="new", shown=cancelled)
    assert again.marker.authenticator == saved


@pytest.mark.parametrize("kind", ["create", "claim", "deleting", "cancel", "takeover", "remove"])
def test_a_marker_write_whose_answer_is_lost_is_recognised_as_this_runs_own(
    world: tuple[Moto, Sandbox], kind: str
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    action = "s3:DeleteMarker" if kind == "remove" else "s3:PutMarker"
    if kind == "create":
        moto.drop_once(action)
        held, wrote = take(s3)
        assert wrote
        assert removal.read_held(s3, "state", ACCOUNT) == held
        return
    held, _ = take(s3)
    if kind == "takeover":
        held = removal.cancel(s3, "state", ACCOUNT, held, "cancel")
    moto.drop_once(action)
    if kind == "claim":
        done = removal.claim(s3, "state", ACCOUNT, held, "first", deleting=False)
        assert done.marker.step == held.marker.step + 1
    elif kind == "deleting":
        done = removal.claim(s3, "state", ACCOUNT, held, "first", deleting=True)
        assert done.marker.deleting_since
    elif kind == "cancel":
        done = removal.cancel(s3, "state", ACCOUNT, held, "first")
        assert done.marker.cancelled_at
    elif kind == "takeover":
        done, wrote = take(s3, token="new", shown=held)
        assert wrote
        assert done.marker.token == "new"
    else:
        removal.remove(s3, "state", ACCOUNT, held)
        assert removal.read(s3, "state", ACCOUNT) is None
        return
    assert removal.read_held(s3, "state", ACCOUNT) == done


def test_a_marker_another_run_wrote_is_not_taken_for_this_runs_lost_answer(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    other = removal.claim(s3, "state", ACCOUNT, held, "other", deleting=False)
    with pytest.raises(removal.MarkerChanged):
        removal.claim(s3, "state", ACCOUNT, held, "mine", deleting=False)
    assert removal.read_held(s3, "state", ACCOUNT) == other


def test_a_marker_that_is_gone_is_a_finished_delete_and_a_changed_one_is_not(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    moved = removal.claim(s3, "state", ACCOUNT, held, "other", deleting=False)
    with pytest.raises(removal.MarkerChanged):
        removal.remove(s3, "state", ACCOUNT, held)
    removal.remove(s3, "state", ACCOUNT, moved)
    removal.remove(s3, "state", ACCOUNT, moved)
    removal.finish(s3, "state", ACCOUNT)
    assert removal.read(s3, "state", ACCOUNT) is None


def test_a_bucket_that_refuses_the_delete_condition_still_gets_the_delete(
    world: tuple[Moto, Sandbox],
) -> None:
    from botocore.exceptions import ClientError

    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)

    class Picky:
        def __init__(self) -> None:
            self.asked: list[bool] = []

        def delete_object(self, **kwargs: Any) -> Any:
            self.asked.append("IfMatch" in kwargs)
            if "IfMatch" in kwargs:
                raise ClientError({"Error": {"Code": "NotImplemented"}}, "DeleteObject")
            return s3.delete_object(**kwargs)

        def get_object(self, **kwargs: Any) -> Any:
            return s3.get_object(**kwargs)

    picky = Picky()
    removal.remove(picky, "state", ACCOUNT, held)
    assert picky.asked == [True, False]
    assert removal.read(s3, "state", ACCOUNT) is None


def test_the_advice_follows_the_marker() -> None:
    plain = removal.Marker("2026-12-01T00:00:00+00:00", ACCOUNT, "us-west-2", "relay", [])
    assert removal.way_on(plain) == (
        "Run `uv run relay cloud down` to finish it, or `uv run relay cloud down --cancel` to "
        "cancel it."
    )
    deleting = replace(plain, deleting_since="2026-12-01T00:05:00+00:00")
    assert removal.way_on(deleting) == "Run `uv run relay cloud down` to finish it."
    assert removal.way_on(None) == "Run `uv run relay cloud down` to finish it."
    cancelled = replace(plain, cancelled_at="2026-12-01T00:05:00+00:00")
    assert "Run `uv run relay cloud up` to put back what it turned off" in removal.way_on(cancelled)


def test_a_recorded_id_that_is_called_something_else_in_the_account_is_refused(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    elsewhere = moto.client("cognito-idp").create_user_pool(PoolName="elsewhere")["UserPool"]["Id"]
    ours = moto.client("cognito-idp").create_user_pool(PoolName="relay-owner")["UserPool"]["Id"]
    link = connection(world)
    ownership.verify_live(link, state(("aws_cognito_user_pool", "main", ours, {})), "relay")
    with pytest.raises(CloudError, match=r"called 'elsewhere', not 'relay-owner'"):
        ownership.verify_live(
            link, state(("aws_cognito_user_pool", "main", elsewhere, {})), "relay"
        )
    ownership.verify_live(
        link, state(("aws_cognito_user_pool", "main", "us-west-2_gone", {})), "relay"
    )
    machine = moto.client("ec2").run_instances(
        ImageId="ami-12345678",
        MinCount=1,
        MaxCount=1,
        TagSpecifications=[
            {"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": "other-worker"}]}
        ],
    )["Instances"][0]["InstanceId"]
    with pytest.raises(CloudError, match=r"called 'other-worker', not 'relay-worker'"):
        ownership.verify_live(link, state(("aws_instance", "worker", machine, {})), "relay")


def test_the_screen_says_what_happens_to_the_apps_key_and_where_the_app_is() -> None:
    from relay_cloud.down_app import Choice

    url = "https://github.com/settings/apps/relay-bot"
    removing = screen(app=Choice(True, False, "relay-bot", url))
    assert (
        "the model provider key, the routing key, the Pushover keys and the GitHub App's key."
        in removing
    )
    assert "stays in AWS" not in removing
    assert (
        f"  The GitHub App 'relay-bot' on GitHub. relay can't delete it. Its settings: {url}\n"
        in (removing)
    )
    keeping = screen(app=Choice(True, True, "relay-bot", url))
    assert f"{KEYS}.\n" in keeping
    assert "The GitHub App's key stays in AWS, as you asked." in keeping


def test_the_screen_lists_only_the_keys_that_are_stored_and_a_changed_settings_file() -> None:
    only = screen(stored_keys=("/relay/secrets/typesafe-api-key",))
    assert "Parameter Store: the routing key." in only
    assert "model provider key" not in only
    assert "Pushover" not in only
    none = screen(stored_keys=())
    assert "The keys relay uses" not in none
    assert "left alone" not in none
    assert "A settings file you changed is left alone." in screen(env_changed=True)


def test_down_is_in_the_help_and_has_the_flag_for_the_apps_key() -> None:
    shown = help_of()
    assert "status" in shown
    assert "down" in shown
    plain = help_of("down")
    assert "--confirm-account" in plain
    assert "--keep-github-app" in plain


def test_the_checks_and_the_stub_read_a_state_whose_addresses_start_with_a_module() -> None:
    root = Path(__file__).resolve().parents[3]
    aws = 'module.relay.provider["registry.opentofu.org/hashicorp/aws"]'
    held = inventory.parse(
        json.dumps(
            {
                "resources": [
                    {
                        "module": "module.relay",
                        "mode": "managed",
                        "type": "aws_s3_bucket",
                        "name": "data",
                        "provider": aws,
                        "instances": [
                            {"index_key": key, "attributes": {"id": f"relay-{key}-ab12cd34"}}
                            for key in ("inputs", "evidence")
                        ],
                    },
                    {
                        "module": "module.relay",
                        "mode": "managed",
                        "type": "aws_acm_certificate",
                        "name": "dashboard",
                        "provider": f"{aws}.us_east_1",
                        "instances": [{"attributes": {"id": "cert"}}],
                    },
                ]
            }
        )
    )
    shown = plan(
        (
            'module.relay.aws_s3_bucket.data["inputs"]',
            "aws_s3_bucket",
            "relay-inputs-ab12cd34",
            ["delete"],
            "managed",
        ),
        (
            'module.relay.aws_s3_bucket.data["evidence"]',
            "aws_s3_bucket",
            "relay-evidence-ab12cd34",
            ["delete"],
            "managed",
        ),
        (
            "module.relay.aws_acm_certificate.dashboard",
            "aws_acm_certificate",
            "cert",
            ["delete"],
            "managed",
        ),
    )
    assert destroy_plan.require_only_recorded_deletions(shown, held) == 3
    assert held.aliases() == ["us_east_1"]
    assert 'alias = "us_east_1"' in stub.text(Checkout(root), held, ACCOUNT, "us-west-2", None)
    with pytest.raises(CloudError, match="is not in the state"):
        destroy_plan.require_only_recorded_deletions(
            plan(
                (
                    "aws_s3_bucket.data",
                    "aws_s3_bucket",
                    "relay-inputs-ab12cd34",
                    ["delete"],
                    "managed",
                )
            ),
            held,
        )


def test_the_screen_lists_only_what_the_state_has() -> None:
    text = screen(
        counts={"aws_ssm_parameter": 3, "aws_cognito_user_pool": 2},
        users=5,
        worker=False,
        has_history=False,
    )
    assert text.split("Not removed")[0].startswith(
        "Remove relay from AWS account 123456789012 (us-west-2)\nProfile: personal. Name prefix: "
        "relay. Set up by relay cloud up on 2026-12-07.\n\nThis will delete, for good:\n"
        "  The login (5 users).\n  3 settings.\n  The keys"
    )


def test_the_screen_says_where_the_credentials_came_from_or_leaves_it_out() -> None:
    assert "Profile: personal. Name prefix: relay." in screen()
    assert "Credentials: from the environment. Name prefix: relay." in screen(
        profile=None, from_environment=True
    )
    plain = screen(profile=None)
    assert "Profile" not in plain
    assert "Credentials" not in plain
    assert "\nName prefix: relay. Set up by" in plain


def test_a_plan_that_imports_or_moves_is_refused() -> None:
    base = plan(
        ("aws_dynamodb_table.main", "aws_dynamodb_table", "relay-main", ["delete"], "managed")
    )
    base["resource_changes"][0]["change"]["importing"] = {"id": "x"}
    with pytest.raises(CloudError, match="is imported or moved"):
        destroy_plan.require_only_recorded_deletions(base, HELD)
    moved = plan(
        ("aws_dynamodb_table.main", "aws_dynamodb_table", "relay-main", ["delete"], "managed")
    )
    moved["resource_changes"][0]["previous_address"] = "aws_dynamodb_table.old"
    with pytest.raises(CloudError, match="is imported or moved"):
        destroy_plan.require_only_recorded_deletions(moved, HELD)


def tree(tmp_path: Path, **files: str) -> Path:
    for name, text in files.items():
        folder = tmp_path / name.split(":")[0]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name.split(":")[1]).write_text(text)
    return tmp_path


def test_what_the_checkout_declares_is_read_from_both_places_infra_can_be(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        **{
            "infra/platform:a.tf": 'resource "aws_s3_bucket" "data" {}\n',
            "infra/relay:b.tf": 'resource "aws_vpc" "worker" {}\nresource "aws_x" "y" {}\n',
        },
    )
    assert ownership.declared(Checkout(root)).resources == {
        ("aws_s3_bucket", "data"),
        ("aws_vpc", "worker"),
        ("aws_x", "y"),
    }
    with pytest.raises(CloudError, match="can't read which resources"):
        ownership.declared(Checkout(tmp_path / "empty"))


@pytest.mark.parametrize(
    "extra",
    [
        ("aws_s3_bucket", "extra", "relay-extra-ab12cd34"),
        ("aws_dynamodb_table", "second", "relay-main"),
        ("aws_vpc", "mine", "vpc-1"),
        ("aws_sns_topic", "mine", "relay-owner"),
    ],
)
def test_a_resource_the_checkout_does_not_declare_is_named_and_refused(
    tmp_path: Path, extra: tuple[str, str, str]
) -> None:
    root = tree(
        tmp_path,
        **{
            "infra/platform:a.tf": 'resource "aws_s3_bucket" "data" {}\n'
            'resource "aws_dynamodb_table" "main" {}\n'
        },
    )
    held = state(
        ("aws_dynamodb_table", "main", "relay-main", {}), (extra[0], extra[1], extra[2], {})
    )
    with pytest.raises(CloudError, match=rf"{extra[0]}\.{extra[1]}, which this checkout's infra"):
        ownership.verify_declared(held, Checkout(root), "relay")
    ownership.verify_declared(
        state(("aws_dynamodb_table", "main", "relay-main", {})), Checkout(root), "relay"
    )


def test_a_module_prefix_does_not_hide_an_undeclared_resource(tmp_path: Path) -> None:
    root = tree(tmp_path, **{"infra/platform:a.tf": 'resource "aws_s3_bucket" "data" {}\n'})
    held = inventory.parse(
        json.dumps(
            {
                "resources": [
                    {
                        "module": "module.relay",
                        "mode": "managed",
                        "type": "aws_s3_bucket",
                        "name": "extra",
                        "provider": AWS,
                        "instances": [{"attributes": {"id": "b"}}],
                    }
                ]
            }
        )
    )
    with pytest.raises(CloudError, match=r"module.relay.aws_s3_bucket.extra"):
        ownership.verify_declared(held, Checkout(root), "relay")


def test_a_rerun_may_only_continue_what_the_marker_recorded() -> None:
    marker = removal.Marker(
        "2026-12-07T10:00:00+00:00",
        ACCOUNT,
        "us-west-2",
        "relay",
        [["aws_dynamodb_table", "relay-main"]],
    )
    removal.require_recorded(marker, state(("aws_dynamodb_table", "main", "relay-main", {})))
    removal.require_recorded(marker, state())
    with pytest.raises(CloudError, match=r"aws_s3_bucket.added, which was not there"):
        removal.require_recorded(
            marker,
            state(
                ("aws_dynamodb_table", "main", "relay-main", {}),
                ("aws_s3_bucket", "added", "b", {}),
            ),
        )


class FakeEc2:
    """An instance whose state follows a script, one entry per look, so a machine that starts
    again, that is pending or stopping, or that never stops can be played. As EC2 does, it
    refuses to stop a machine that is still pending."""

    def __init__(self, states: list[str], *, never: bool = False) -> None:
        self.states = states
        self.never = never
        self.stops = 0
        self.seen = ""
        self.waited: list[str] = []
        self.never_says = "Max attempts exceeded"

    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:  # noqa: N803
        self.seen = self.states[0] if len(self.states) == 1 else self.states.pop(0)
        return {"Reservations": [{"Instances": [{"State": {"Name": self.seen}}]}]}

    def stop_instances(self, InstanceIds: list[str]) -> None:  # noqa: N803
        if self.seen == "pending":
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "IncorrectInstanceState"}}, "StopInstances")
        self.stops += 1

    def get_waiter(self, name: str) -> Any:
        owner = self

        class Waiter:
            def wait(self, **kwargs: Any) -> None:
                owner.waited.append(name)
                if owner.never:
                    from botocore.exceptions import WaiterError

                    raise WaiterError(name, owner.never_says, {})
                owner.seen = "running" if name == "instance_running" else "stopped"

        return Waiter()


class FakeLambda:
    def __init__(self, timeout: int = 60) -> None:
        self.timeout = timeout
        self.held: list[tuple[str, int]] = []

    def put_function_concurrency(self, **kwargs: Any) -> None:
        self.held.append((kwargs["FunctionName"], kwargs["ReservedConcurrentExecutions"]))

    def get_function_configuration(self, FunctionName: str) -> dict[str, int]:  # noqa: N803
        return {"Timeout": self.timeout}


WORKER = state(
    ("aws_instance", "worker", "i-1", {}),
    ("aws_lambda_function", "lifecycle", "relay-lifecycle", {"function_name": "relay-lifecycle"}),
)


def keep(ec2: FakeEc2, lam: FakeLambda) -> tuple[list[str], list[float]]:
    said: list[str] = []
    slept: list[float] = []
    halt.keep_stopped(ec2, lam, WORKER, said.append, poll=0.1, sleep=slept.append)
    return said, slept


def test_the_lifecycle_function_is_held_at_zero_by_the_name_the_state_records() -> None:
    lam = FakeLambda()
    halt.hold_lifecycle(lam, WORKER)
    assert lam.held == [("relay-lifecycle", 0)]
    halt.hold_lifecycle(lam, state(("aws_instance", "worker", "i-1", {})))
    assert len(lam.held) == 1


def test_a_machine_that_stays_stopped_is_stopped_once_and_nothing_is_waited_for() -> None:
    ec2 = FakeEc2(["running", "stopped"])
    said, slept = keep(ec2, FakeLambda())
    assert (ec2.stops, said, slept) == (1, [], [])


def test_a_machine_that_is_already_stopped_is_left_alone() -> None:
    ec2 = FakeEc2(["stopped"])
    assert keep(ec2, FakeLambda()) == ([], [])
    assert ec2.stops == 0


def test_a_machine_that_is_stopping_is_waited_for_and_not_stopped_again() -> None:
    ec2 = FakeEc2(["stopping", "stopped"])
    keep(ec2, FakeLambda())
    assert ec2.stops == 0


def test_a_machine_that_is_pending_is_waited_for_until_it_runs_and_then_stopped() -> None:
    ec2 = FakeEc2(["pending", "stopped"])
    keep(ec2, FakeLambda())
    assert ec2.stops == 1
    assert ec2.waited == ["instance_running", "instance_stopped"]


def test_a_machine_the_api_started_again_waits_out_the_functions_timeout_once() -> None:
    ec2 = FakeEc2(["running", "running", "running", "stopped"])
    said, slept = keep(ec2, FakeLambda(timeout=90))
    assert slept == [90]
    assert ec2.stops == 2
    assert "started again while I was stopping it. I'm waiting 90 seconds" in said[0]


def test_a_machine_that_keeps_starting_stops_the_run_and_says_so() -> None:
    ec2 = FakeEc2(["running", "running", "running", "pending"])
    with pytest.raises(CloudError, match="pending again after I stopped it twice"):
        keep(ec2, FakeLambda())


def test_a_wait_that_times_out_stops_the_run_and_says_what_stays_done() -> None:
    ec2 = FakeEc2(["running"], never=True)
    with pytest.raises(CloudError, match=r"still not stopped after 10 minutes\. Run me again\."):
        keep(ec2, FakeLambda())


def test_the_call_that_sends_only_the_protection_opens_sign_up_which_is_why_it_is_not_used(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    cognito = moto.client("cognito-idp")
    made = cognito.create_user_pool(
        PoolName="relay-owner",
        DeletionProtection="ACTIVE",
        AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
    )["UserPool"]["Id"]
    cognito.update_user_pool(UserPoolId=made, DeletionProtection="INACTIVE")
    after = cognito.describe_user_pool(UserPoolId=made)["UserPool"]
    assert after["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is False


def test_one_session_keeps_the_credentials_it_began_with_and_a_fresh_one_reads_them_again(
    world: tuple[Moto, Sandbox],
) -> None:
    from relay_cloud.aws import Connection

    moto, sandbox = world
    one = Connection("stand-in", "us-west-2", StandIn(moto.endpoint), True)
    many = Connection("stand-in", "us-west-2", StandIn(moto.endpoint))
    assert one.client("sts").get_caller_identity()["Account"] == ACCOUNT
    assert many.client("sts").get_caller_identity()["Account"] == ACCOUNT
    keys = moto.client("sts").assume_role(
        RoleArn="arn:aws:iam::210987654321:role/elsewhere", RoleSessionName="swap"
    )["Credentials"]
    sandbox.use_keys(keys["AccessKeyId"], keys["SecretAccessKey"], keys["SessionToken"])
    assert one.client("sts").get_caller_identity()["Account"] == ACCOUNT
    assert one.fresh("sts").get_caller_identity()["Account"] == "210987654321"
    assert many.client("sts").get_caller_identity()["Account"] == "210987654321"


def test_a_hold_the_account_refuses_is_said_and_the_run_carries_on() -> None:
    from botocore.exceptions import ClientError

    class Refusing(FakeLambda):
        def put_function_concurrency(self, **kwargs: Any) -> None:
            raise ClientError(
                {"Error": {"Code": "InvalidParameterValueException"}}, "PutFunctionConcurrency"
            )

    said = halt.hold_lifecycle(Refusing(), WORKER)
    assert (
        said
        == "Lambda would not hold the function relay-lifecycle (InvalidParameterValueException)"
    )

    class Denied(FakeLambda):
        def put_function_concurrency(self, **kwargs: Any) -> None:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException"}}, "PutFunctionConcurrency"
            )

    with pytest.raises(CloudError, match="lambda:PutFunctionConcurrency"):
        halt.hold_lifecycle(Denied(), WORKER)


def test_the_settings_sent_back_are_the_ones_the_update_call_accepts() -> None:
    import botocore.session

    real = {
        "Id": "us-west-2_x",
        "Name": "relay-owner",
        "Arn": "arn:x",
        "LastModifiedDate": "now",
        "Policies": {
            "PasswordPolicy": {"MinimumLength": 14, "TemporaryPasswordValidityDays": 7},
            "Unknown": 1,
        },
        "AdminCreateUserConfig": {
            "AllowAdminCreateUserOnly": True,
            "UnusedAccountValidityDays": 7,
        },
        "MfaConfiguration": "OPTIONAL",
        "UserPoolTier": "ESSENTIALS",
        "DeletionProtection": "ACTIVE",
        "EstimatedNumberOfUsers": 1,
    }
    sent = protections.settings_for_update(real)
    shape = (
        botocore.session.get_session()
        .get_service_model("cognito-idp")
        .operation_model("UpdateUserPool")
        .input_shape
    )
    assert shape is not None
    assert set(sent) <= set(shape.members) - {"UserPoolId", "DeletionProtection"}
    assert sent["PoolName"] == "relay-owner"
    assert sent["AdminCreateUserConfig"] == {"AllowAdminCreateUserOnly": True}
    assert sent["Policies"] == {
        "PasswordPolicy": {"MinimumLength": 14, "TemporaryPasswordValidityDays": 7}
    }
    assert sent["MfaConfiguration"] == "OPTIONAL"
    assert "Id" not in sent
    assert "Arn" not in sent
    assert real["AdminCreateUserConfig"] == {
        "AllowAdminCreateUserOnly": True,
        "UnusedAccountValidityDays": 7,
    }
    alone = {"AdminCreateUserConfig": {"UnusedAccountValidityDays": 7}}
    assert protections.settings_for_update(alone) == alone


def test_the_stand_in_refuses_the_pair_a_real_pool_reads_back_with(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    cognito = moto.client("cognito-idp")
    made = cognito.create_user_pool(PoolName="relay-owner")["UserPool"]["Id"]
    both = {
        "AdminCreateUserConfig": {"UnusedAccountValidityDays": 7},
        "Policies": {"PasswordPolicy": {"TemporaryPasswordValidityDays": 7}},
    }
    with pytest.raises(ClientError, match="TemporaryPasswordValidityDays in PasswordPolicy"):
        cognito.update_user_pool(UserPoolId=made, **both)


def test_what_the_checkout_renamed_from_is_accepted_chains_included(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        **{
            "infra/platform:a.tf": 'resource "aws_s3_bucket" "now" {}\n'
            "moved {\n  from = aws_s3_bucket.before\n  to = aws_s3_bucket.middle\n}\n"
            "moved {\n  from = aws_s3_bucket.middle\n  to   = module.relay.aws_s3_bucket.now\n}\n"
            'moved {\n  from = module.x.aws_s3_bucket.data["inputs"]\n  to = aws_s3_bucket.now\n}\n',
        },
    )
    known = ownership.declared(Checkout(root))
    assert known.renamed_from == {
        ("aws_s3_bucket", "before"),
        ("aws_s3_bucket", "middle"),
        ("aws_s3_bucket", "data"),
    }
    held = state(("aws_s3_bucket", "before", "relay-inputs-ab12cd34", {}))
    ownership.verify_declared(held, Checkout(root), "relay")
    other = state(("aws_s3_bucket", "never", "b", {}))
    with pytest.raises(CloudError, match=r"still names the old address in a `moved` block"):
        ownership.verify_declared(other, Checkout(root), "relay")


def test_a_for_each_key_comes_from_the_infra_and_never_from_the_state(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        **{
            "infra/platform:a.tf": 'locals {\n  data_buckets = toset(["inputs", "evidence"])\n'
            "  worker_config = {\n    table_name = aws_dynamodb_table.main.name\n"
            "    region     = var.region\n  }\n  worker_hand_edited = {\n"
            '    "/relay/host/release" = var.worker_release\n  }\n}\n'
            'resource "aws_s3_bucket" "data" {}\n'
            'resource "aws_ssm_parameter" "worker_config" {}\n'
            'resource "aws_ssm_parameter" "worker_hand_edited" {}\n',
        },
    )

    def keyed(kind: str, name: str, key: str, ident: str) -> inventory.Inventory:
        return inventory.parse(
            json.dumps(
                {
                    "resources": [
                        {
                            "mode": "managed",
                            "type": kind,
                            "name": name,
                            "provider": AWS,
                            "instances": [{"index_key": key, "attributes": {"id": ident}}],
                        }
                    ]
                }
            )
        )

    ownership.verify_declared(
        keyed("aws_s3_bucket", "data", "inputs", "relay-inputs-ab12cd34"), Checkout(root), "relay"
    )
    ownership.verify_declared(
        keyed("aws_ssm_parameter", "worker_config", "region", "/relay/config/region"),
        Checkout(root),
        "relay",
    )
    ownership.verify_declared(
        keyed(
            "aws_ssm_parameter", "worker_hand_edited", "/relay/host/release", "/relay/host/release"
        ),
        Checkout(root),
        "relay",
    )
    with pytest.raises(CloudError, match="has no 'extra' for it"):
        ownership.verify_declared(
            keyed("aws_s3_bucket", "data", "extra", "relay-extra-ab12cd34"), Checkout(root), "relay"
        )
    with pytest.raises(CloudError, match="has no 'secret' for it"):
        ownership.verify_declared(
            keyed("aws_ssm_parameter", "worker_config", "secret", "/relay/config/secret"),
            Checkout(root),
            "relay",
        )
    with pytest.raises(CloudError, match="which is not what this checkout's infra names it"):
        ownership.verify_declared(
            keyed("aws_s3_bucket", "data", "inputs", "relay-evidence-ab12cd34"),
            Checkout(root),
            "relay",
        )
    with pytest.raises(CloudError, match="which is not what this checkout's infra names it"):
        ownership.verify_declared(
            keyed("aws_ssm_parameter", "worker_config", "region", "/relay/secrets/x"),
            Checkout(root),
            "relay",
        )


def test_a_waiter_that_fails_for_another_reason_than_time_says_what_state_the_machine_is_in() -> (
    None
):
    ec2 = FakeEc2(["running", "running"], never=True)
    ec2.never_says = "Waiter encountered a terminal failure state"
    with pytest.raises(CloudError, match=r"to stop: it is running, which is not a state that ends"):
        keep(ec2, FakeLambda())


REAL_POOL: dict[str, Any] = {
    "Id": "us-west-2_AbCdEf123",
    "Name": "relay-owner",
    "Policies": {
        "PasswordPolicy": {
            "MinimumLength": 14,
            "RequireUppercase": True,
            "RequireLowercase": True,
            "RequireNumbers": True,
            "RequireSymbols": True,
            "PasswordHistorySize": 0,
            "TemporaryPasswordValidityDays": 7,
        },
        "SignInPolicy": {"AllowedFirstAuthFactors": ["PASSWORD"]},
    },
    "DeletionProtection": "ACTIVE",
    "LambdaConfig": {},
    "LastModifiedDate": "2026-12-07T10:00:00+00:00",
    "CreationDate": "2026-12-07T10:00:00+00:00",
    "SchemaAttributes": [{"Name": "sub", "AttributeDataType": "String", "Required": True}],
    "AutoVerifiedAttributes": ["email"],
    "UsernameAttributes": ["email"],
    "VerificationMessageTemplate": {"DefaultEmailOption": "CONFIRM_WITH_CODE"},
    "EmailVerificationMessage": "Your verification code is {####}. ",
    "EmailVerificationSubject": "Your verification code",
    "SmsVerificationMessage": "Your verification code is {####}. ",
    "MfaConfiguration": "OPTIONAL",
    "EstimatedNumberOfUsers": 1,
    "EmailConfiguration": {"EmailSendingAccount": "COGNITO_DEFAULT"},
    "UserPoolTags": {"project": "relay"},
    "AdminCreateUserConfig": {
        "AllowAdminCreateUserOnly": True,
        "UnusedAccountValidityDays": 7,
        "InviteMessageTemplate": {"EmailSubject": "Your temporary password"},
    },
    "UsernameConfiguration": {"CaseSensitive": False},
    "Arn": "arn:aws:cognito-idp:us-west-2:123456789012:userpool/us-west-2_AbCdEf123",
    "AccountRecoverySetting": {"RecoveryMechanisms": [{"Priority": 1, "Name": "verified_email"}]},
    "UserPoolTier": "ESSENTIALS",
    "Domain": "relay-ab12cd34",
}


def test_a_pool_as_a_real_one_reads_back_is_sent_back_in_what_the_update_accepts() -> None:
    sent = protections.settings_for_update(REAL_POOL)
    assert "EmailVerificationMessage" not in sent
    assert "EmailVerificationSubject" not in sent
    assert "SmsVerificationMessage" not in sent
    assert sent["VerificationMessageTemplate"] == {"DefaultEmailOption": "CONFIRM_WITH_CODE"}
    assert sent["AdminCreateUserConfig"] == {
        "AllowAdminCreateUserOnly": True,
        "InviteMessageTemplate": {"EmailSubject": "Your temporary password"},
    }
    assert sent["PoolName"] == "relay-owner"
    assert sent["Policies"]["SignInPolicy"] == {"AllowedFirstAuthFactors": ["PASSWORD"]}
    assert sent["UserPoolTags"] == {"project": "relay"}
    for never in (
        "Id",
        "Arn",
        "SchemaAttributes",
        "UsernameAttributes",
        "Domain",
        "EstimatedNumberOfUsers",
        "UsernameConfiguration",
        "LastModifiedDate",
        "CreationDate",
        "DeletionProtection",
    ):
        assert never not in sent, never
    without_template = {k: v for k, v in REAL_POOL.items() if k != "VerificationMessageTemplate"}
    assert "EmailVerificationSubject" in protections.settings_for_update(without_template)


class PoolWith:
    """A pool, with the calls made on it recorded."""

    def __init__(
        self, protection: str = "ACTIVE", *, refuses: bool = False, resets: bool = False
    ) -> None:
        self.protection = protection
        self.refuses = refuses
        self.resets = resets
        self.calls: list[str] = []
        self.sent: dict[str, Any] = {}
        self.authenticator: dict[str, Any] = {
            "MfaConfiguration": "OPTIONAL",
            "SoftwareTokenMfaConfiguration": {"Enabled": True},
        }
        self.set_to: dict[str, Any] = {}

    def get_user_pool_mfa_config(self, **kwargs: Any) -> Any:
        self.calls.append("GetUserPoolMfaConfig")
        return {**self.authenticator, "ResponseMetadata": {"HTTPStatusCode": 200}}

    def set_user_pool_mfa_config(self, **kwargs: Any) -> None:
        self.calls.append("SetUserPoolMfaConfig")
        self.set_to = kwargs
        self.authenticator = {k: v for k, v in kwargs.items() if k != "UserPoolId"}

    def describe_user_pool(self, **kwargs: Any) -> Any:
        self.calls.append("DescribeUserPool")
        return {"UserPool": {**REAL_POOL, "DeletionProtection": self.protection}}

    def update_user_pool(self, **kwargs: Any) -> None:
        from botocore.exceptions import ClientError

        self.calls.append("UpdateUserPool")
        if self.refuses:
            raise ClientError(
                {"Error": {"Code": "InvalidParameterException", "Message": "That is not valid."}},
                "UpdateUserPool",
            )
        self.sent = kwargs
        self.protection = kwargs["DeletionProtection"]
        if self.resets:
            self.authenticator = {"MfaConfiguration": "OPTIONAL"}


def test_the_calls_to_cognito_for_one_pool_are_a_read_and_one_update_with_what_was_read() -> None:
    pool = PoolWith()
    assert protections._pool_off(pool, "us-west-2_AbCdEf123", lambda: None)
    assert pool.calls == [
        "DescribeUserPool",
        "GetUserPoolMfaConfig",
        "UpdateUserPool",
        "GetUserPoolMfaConfig",
    ]
    assert pool.protection == "INACTIVE"
    assert pool.sent["MfaConfiguration"] == "OPTIONAL"
    assert pool.sent["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert pool.sent["PoolName"] == "relay-owner"


def test_an_authenticator_app_the_update_reset_is_set_again_and_one_it_kept_is_left() -> None:
    reset = PoolWith(resets=True)
    assert protections._pool_off(reset, "us-west-2_AbCdEf123", lambda: None)
    assert reset.calls[-1] == "SetUserPoolMfaConfig"
    assert reset.set_to == {
        "UserPoolId": "us-west-2_AbCdEf123",
        "MfaConfiguration": "OPTIONAL",
        "SoftwareTokenMfaConfiguration": {"Enabled": True},
    }
    kept = PoolWith()
    assert protections._pool_off(kept, "us-west-2_AbCdEf123", lambda: None)
    assert "SetUserPoolMfaConfig" not in kept.calls


def test_a_pool_that_already_has_the_protection_wanted_is_only_read() -> None:
    pool = PoolWith("INACTIVE")
    assert not protections._pool_off(pool, "us-west-2_AbCdEf123", lambda: None)
    assert pool.calls == ["DescribeUserPool"]


def test_settings_cognito_refuses_are_named_as_such_and_nothing_in_the_pool_changed() -> None:
    pool = PoolWith(refuses=True)
    with pytest.raises(CloudError) as refusal:
        protections._pool_off(pool, "us-west-2_AbCdEf123", lambda: None)
    said = str(refusal.value)
    assert "Cognito refused the settings I sent back" in said
    assert "That is not valid." in said
    assert "Nothing in the pool changed." in said
    assert "permission" not in said
    assert pool.protection == "ACTIVE"
    assert pool.calls == ["DescribeUserPool", "GetUserPoolMfaConfig", "UpdateUserPool"]


def test_a_table_that_already_has_the_protection_wanted_is_not_updated(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ddb = moto.client("dynamodb")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
        DeletionProtectionEnabled=False,
    )
    held = state(("aws_dynamodb_table", "main", "relay-main", {"name": "relay-main"}))
    moto.forget_calls()
    assert protections.lift(ddb, moto.client("cognito-idp"), held) == []
    assert [c["action"] for c in moto.writes()] == []


def test_what_is_lifted_is_told_as_soon_as_it_is_lifted(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    ddb = moto.client("dynamodb")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
        DeletionProtectionEnabled=True,
    )
    held = state(
        ("aws_dynamodb_table", "main", "relay-main", {"name": "relay-main"}),
        ("aws_cognito_user_pool", "main", "us-west-2_gone", {}),
    )
    told: list[str] = []
    with pytest.raises(CloudError):
        protections.lift(ddb, PoolWith(refuses=True), held, told.append)
    assert told == ["lifted the deletion protection on the table relay-main"]


def test_a_cancelled_removal_is_said_on_the_screen_of_the_one_that_starts_over() -> None:
    text = screen(cancelled_on="2026-12-05T10:00:00+00:00")
    assert (
        "A removal of this install was cancelled on 2026-12-05. This run starts a new one." in text
    )
    assert "This run finishes it." not in text


def test_a_removal_acts_only_on_the_marker_its_screen_showed(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    s3 = state_bucket(moto)

    def go(shown: removal.Held | None) -> None:
        held, _ = take(s3, "relay", "mine", shown)
        removal.claim(s3, "state", ACCOUNT, held, "mine", deleting=False)

    def stale(shown: removal.Held | None, match: str) -> None:
        with pytest.raises(removal.MarkerChanged, match=match):
            go(shown)

    # the screen showed none, and another down created one since
    other, _ = take(s3, "relay", "other")
    stale(None, "appeared")
    # the screen showed this one, and a cancel landed since: its ETag is old
    cancelled = removal.cancel(s3, "state", ACCOUNT, other, "cancel")
    stale(other, "changed")
    # the screen showed this one, and a cancel and a finished up removed it
    removal.remove(s3, "state", ACCOUNT, cancelled)
    stale(other, "changed")
    # the screen showed none and there is still none: it is created
    held, wrote = take(s3, "relay", "mine", None)
    assert wrote
    # the screen showed a cancelled marker, and it is the one there: it is taken over
    cancelled = removal.cancel(s3, "state", ACCOUNT, held, "cancel")
    taken, wrote = take(s3, "relay", "mine", cancelled)
    assert wrote
    assert taken.marker.cancelled_at == ""
    # the screen showed a cancelled marker, and a newer cancelled one is there
    newer = removal.cancel(s3, "state", ACCOUNT, taken, "cancel")
    with pytest.raises(removal.MarkerChanged):
        take(s3, "relay", "late", cancelled)
    assert removal.read_held(s3, "state", ACCOUNT) == newer


def test_a_plain_delete_reads_the_marker_first_and_stops_if_another_run_wrote_it(
    world: tuple[Moto, Sandbox],
) -> None:
    from botocore.exceptions import ClientError

    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    moved = removal.claim(s3, "state", ACCOUNT, held, "other", deleting=False)

    class Picky:
        def delete_object(self, **kwargs: Any) -> Any:
            if "IfMatch" in kwargs:
                raise ClientError({"Error": {"Code": "NotImplemented"}}, "DeleteObject")
            raise AssertionError("the plain delete went ahead over another run's marker")

        def get_object(self, **kwargs: Any) -> Any:
            return s3.get_object(**kwargs)

    with pytest.raises(removal.MarkerChanged):
        removal.remove(Picky(), "state", ACCOUNT, held)
    assert removal.read_held(s3, "state", ACCOUNT) == moved


def test_every_call_that_turns_something_off_is_preceded_by_a_look_at_the_marker() -> None:
    class StopError(Exception):
        pass

    def guard() -> None:
        raise StopError

    class Events:
        def disable_rule(self, **kwargs: Any) -> None:
            raise AssertionError("turned off after the guard stopped it")

    held = state(
        ("aws_cloudwatch_event_rule", "lifecycle", "r", {"name": "relay-lifecycle-schedule"}),
        (
            "aws_lambda_function",
            "lifecycle",
            "relay-lifecycle",
            {"function_name": "relay-lifecycle"},
        ),
        ("aws_instance", "worker", "i-1", {}),
    )
    with pytest.raises(StopError):
        halt.disable_schedule(Events(), held, guard)
    lam = FakeLambda()
    with pytest.raises(StopError):
        halt.hold_lifecycle(lam, held, guard)
    assert lam.held == []
    ec2 = FakeEc2(["running", "stopped"])
    with pytest.raises(StopError):
        halt.stop_worker(ec2, held, poll=0.1, guard=guard)
    assert ec2.stops == 0
    pool = PoolWith()
    with pytest.raises(StopError):
        protections._pool_off(pool, "us-west-2_AbCdEf123", guard)
    assert pool.calls == ["DescribeUserPool"]


def claims_on(s3: Any, held: removal.Held, progress: Any) -> Any:
    from types import SimpleNamespace

    from relay_cloud import down

    run = SimpleNamespace(bucket="state", account=ACCOUNT)
    return down.Claims(run, s3, held, "first", progress)  # type: ignore[arg-type]


def test_the_real_check_says_something_may_be_off_only_once_it_passes(
    world: tuple[Moto, Sandbox],
) -> None:
    from relay_cloud import down

    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    progress = down.Progress()
    claims = claims_on(s3, held, progress)
    claims.next()
    claims.held = held
    pool = PoolWith()
    with pytest.raises(removal.MarkerChanged):
        protections._pool_off(pool, "us-west-2_AbCdEf123", claims.check)
    assert progress.off is False
    assert progress.sentence() == "I changed nothing."
    claims.held = removal.read_held(s3, "state", ACCOUNT)
    claims.check()
    assert progress.off is True
    assert progress.sentence() == "Some settings may be turned off, and I stopped there."


def test_a_change_after_the_check_says_settings_may_be_off_and_how_to_put_them_back(
    world: tuple[Moto, Sandbox],
) -> None:
    from relay_cloud import down

    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    removal.cancel(s3, "state", ACCOUNT, held, "first")
    message = str(down._changed(s3, "state", ACCOUNT, down.Progress(off=True), "first"))
    assert "I changed nothing" not in message
    assert "may be turned off" in message
    assert "relay cloud up" in message
    removal.remove(s3, "state", ACCOUNT, removal.read_held(s3, "state", ACCOUNT))  # type: ignore[arg-type]
    message = str(down._changed(s3, "state", ACCOUNT, down.Progress(off=True), "first"))
    assert "I changed nothing" not in message
    assert "relay cloud up" in message


def test_a_cancel_during_the_protections_group_is_the_changed_marker_not_a_generic_error(
    world: tuple[Moto, Sandbox],
) -> None:
    from types import SimpleNamespace

    from relay_cloud import down

    moto, _ = world
    ddb = moto.client("dynamodb")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
        DeletionProtectionEnabled=True,
    )
    s3 = state_bucket(moto)
    held, _ = take(s3)
    progress = down.Progress()
    claims = claims_on(s3, held, progress)
    removal.cancel(s3, "state", ACCOUNT, held, "first")
    run = SimpleNamespace(
        bucket="state", account=ACCOUNT, connection=SimpleNamespace(client=moto.client)
    )
    with pytest.raises(removal.MarkerChanged):
        down._lift(
            run,  # type: ignore[arg-type]
            state(("aws_dynamodb_table", "main", "relay-main", {"name": "relay-main"})),
            progress,
            False,
            claims,
        )
    assert ddb.describe_table(TableName="relay-main")["Table"]["DeletionProtectionEnabled"]
    assert progress.off is False


def test_a_marker_that_is_not_json_names_the_object_to_delete_and_when_that_is_safe(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3 = state_bucket(moto)
    s3.put_object(Bucket="state", Key=settings.REMOVING_KEY, Body=b"not json")
    with pytest.raises(CloudError) as caught:
        removal.read_held(s3, "state", ACCOUNT)
    text = str(caught.value)
    assert f"s3://state/{settings.REMOVING_KEY}" in text
    assert "safe when no earlier removal turned anything off or deleted anything" in text
    assert "relay cloud up" in text


@pytest.mark.parametrize("records", [False, True])
def test_a_finish_that_cannot_prove_the_removal_returns_false_and_keeps_the_marker(
    world: tuple[Moto, Sandbox], records: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace

    from relay_cloud import down

    moto, _ = world
    s3 = state_bucket(moto)
    held, _ = take(s3)
    if records:
        s3.put_object(
            Bucket="state",
            Key=settings.STATE_KEY,
            Body=json.dumps(
                {
                    "resources": [
                        {
                            "mode": "managed",
                            "type": "aws_s3_bucket",
                            "name": "x",
                            "provider": AWS,
                            "instances": [{"attributes": {"id": "x"}}],
                        }
                    ]
                }
            ).encode(),
        )
    run = SimpleNamespace(bucket="state", account=ACCOUNT)
    assert down._finish(run, s3) is False  # type: ignore[arg-type]
    shown = capsys.readouterr().out
    assert ("still records 1 resource" if records else "could not read") in shown
    assert removal.read_held(s3, "state", ACCOUNT) == held


def test_a_stacks_inventory_has_the_names_the_groups_look_for() -> None:
    things = [
        ["aws_dynamodb_table", "relay-main"],
        ["aws_lambda_function", "relay-lifecycle"],
        ["aws_cognito_user_pool", "us-west-2_abc"],
        ["aws_s3_bucket", "relay-inputs-1234abcd"],
        ["aws_s3_bucket", "relay-dashboard-1234abcd"],
        ["aws_instance", "i-0123456789abcdef0"],
        ["aws_cloudwatch_event_rule", "relay-lifecycle-schedule"],
    ]
    found = down_stack.inventory_of(things, "relay", ACCOUNT, "RELAY_API_URL=x\n")
    assert found.attribute("aws_dynamodb_table", "main", "name") == "relay-main"
    assert halt.lifecycle_name(found) == "relay-lifecycle"
    assert found.one("aws_instance", "worker") is not None
    assert [r.index for r in found.of("aws_s3_bucket")] == ["inputs", None]
    assert found.output("cli_env") == "RELAY_API_URL=x\n"
    assert [[r.type, r.id] for r in found.resources] == things


def test_the_screen_for_a_stack_says_who_deletes_what() -> None:
    from relay_cloud.down_screen import STACK_NOTE

    shown = screen(stack=True)
    assert STACK_NOTE in shown
    assert "Your stack deletes this when you take the module block out of it" in shown
    assert "You can run it again if it stops." in shown
    assert "25 minutes" not in shown
    above = shown.split("Your stack deletes this")[0]
    assert "The worker machine" not in above
    assert "The worker machine" in shown.split("Your stack deletes this")[1]
    assert "Your stack deletes" not in screen()


def test_the_way_on_after_a_cancel_in_a_stack_is_to_cancel_once_more() -> None:
    cancelled = replace(
        removal.Marker("2026-12-01T00:00:00+00:00", ACCOUNT, "us-west-2", "relay", []),
        cancelled_at="2026-12-01T00:05:00+00:00",
    )
    assert "relay cloud up" in removal.way_on(cancelled)
    assert "`uv run relay cloud down --cancel` once more" in removal.way_on(cancelled, stack=True)


def test_the_screen_names_the_ntfy_settings_when_any_is_stored() -> None:
    only = screen(stored_keys=("/relay/secrets/ntfy-topic",))
    assert "Parameter Store: the ntfy settings." in only
    assert "Pushover" not in only
    assert {f"/relay/secrets/ntfy-{part}" for part in ("topic", "url", "token")} <= set(
        down_params.removable(keep_app_key=True)
    )

"""`down` on an install the real `up` made: the real command, real OpenTofu, the stand-in.

The first test removes an install and cuts the command after every step, then runs it again, and
says what each cut leaves. The stand-in models the table's and the pool's deletion protection and a
bucket that is not empty, so a destroy that skipped the steps before it would fail here."""

import uuid
from typing import Any

import pytest
from an_install import READ_ARGS, STATE_BUCKET, Installed, install

from aws_sandbox import REGION
from relay_cloud import settings
from stand_in_world import ACCOUNT, Moto, Result, Terminal, is_write, run_without_terminal

pytestmark = pytest.mark.tofu

CONFIRM = ["--confirm-account", ACCOUNT]
STEPS = ("marker", "rule", "worker", "protections", "emptied", "plan")


def down(installed: Installed, *args: str, stop: str | None = None) -> Result:
    return run_without_terminal(
        installed.sandbox, [*READ_ARGS, *CONFIRM, *args], stop_after=stop, command="down"
    )


def names(installed: Installed) -> dict[str, str]:
    """The data buckets by purpose, and the dashboard's, as the state records them."""
    found = {str(r.index): r.id for r in installed.inventory().of("aws_s3_bucket") if r.index}
    found["dashboard"] = installed.inventory().one("aws_s3_bucket", "dashboard").id  # type: ignore[union-attr]
    return found


def seed(installed: Installed) -> None:
    """Versions, a delete marker and an unfinished upload in each data bucket, and three runs."""
    s3 = installed.moto.client("s3")
    for bucket in (names(installed)[k] for k in ("inputs", "evidence", "reports")):
        s3.put_object(Bucket=bucket, Key="a/1.txt", Body=b"x" * 100)
        s3.put_object(Bucket=bucket, Key="a/1.txt", Body=b"y" * 100)
        s3.put_object(Bucket=bucket, Key="b.txt", Body=b"z")
        s3.delete_object(Bucket=bucket, Key="b.txt")
        s3.create_multipart_upload(Bucket=bucket, Key="big.bin")
    table = installed.inventory().attribute("aws_dynamodb_table", "main", "name")
    ddb = installed.moto.client("dynamodb")
    for number in range(3):
        run = str(uuid.uuid4())
        ddb.put_item(
            TableName=table,
            Item={
                "pk": {"S": f"RUN#{run}"},
                "sk": {"S": "RUN"},
                "gsi1pk": {"S": "RUNS"},
                "gsi1sk": {"S": f"2026-12-0{number + 1}#{run}"},
                "record": {"S": "{}"},
            },
        )


def versions(moto: Moto, bucket: str) -> int:
    s3 = moto.client("s3")
    found = s3.list_object_versions(Bucket=bucket)
    uploads = s3.list_multipart_uploads(Bucket=bucket).get("Uploads", [])
    return len(found.get("Versions", [])) + len(found.get("DeleteMarkers", [])) + len(uploads)


def left(moto: Moto) -> dict[str, Any]:
    """What the stand-in still holds of the platform, by service."""
    return {
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
        "pools": moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"],
        "functions": moto.client("lambda").list_functions()["Functions"],
        "buckets": [
            b["Name"]
            for b in moto.client("s3").list_buckets()["Buckets"]
            if b["Name"] != STATE_BUCKET
        ],
        "distributions": moto.client("cloudfront")
        .list_distributions()
        .get("DistributionList", {})
        .get("Items", []),
        "roles": [r["RoleName"] for r in moto.client("iam").list_roles()["Roles"]],
        "instances": [
            i
            for r in moto.client("ec2").describe_instances()["Reservations"]
            for i in r["Instances"]
            if i["State"]["Name"] != "terminated"
        ],
        "topics": moto.client("sns").list_topics()["Topics"],
        "parameters": [
            p["Name"]
            for p in moto.client("ssm").describe_parameters(
                ParameterFilters=[{"Key": "Path", "Option": "Recursive", "Values": ["/relay"]}]
            )["Parameters"]
            if not p["Name"].startswith("/relay/secrets/")
        ],
    }


@pytest.fixture
def fresh(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    installed = install(stand_in_server, tmp_path_factory.mktemp("down"))
    seed(installed)
    return installed


def test_cut_after_every_step_and_run_again_it_ends_with_nothing_of_the_platform(
    fresh: Installed,
) -> None:
    moto = fresh.moto
    moto.beats = False
    all_buckets = names(fresh)
    assert fresh.table_protected() is True
    assert fresh.pool_protection() == "ACTIVE"
    assert fresh.rule_state() == "ENABLED"
    assert fresh.machine_state() == "running"
    moto.forget_calls()

    first = down(fresh, stop="marker")
    assert first.code == 3, first.output
    assert "stopped after marker" in first.output
    assert f"Remove relay from AWS account {ACCOUNT} ({REGION})" in first.output
    assert (
        "Your history: 3 runs, and 3 files (300 bytes) in the evidence, inputs and reports "
        "buckets, and every earlier version of those files."
    ) in first.output
    assert "The worker machine and its 64 GB disk." in first.output
    assert "The worker is awake. It may be in the middle of a run, and that run is lost." in (
        first.output
    )
    assert fresh.marker_versions() == 1
    assert (fresh.rule_state(), fresh.machine_state()) == ("ENABLED", "running")
    assert (fresh.table_protected(), fresh.pool_protection()) == (True, "ACTIVE")
    assert all(versions(moto, b) for b in all_buckets.values())

    done = down(fresh, stop="rule")
    assert done.code == 3, done.output
    assert "A removal of this install began on" in done.output
    assert fresh.marker_versions() == 1
    assert (fresh.rule_state(), fresh.machine_state()) == ("DISABLED", "running")
    held = moto.client("lambda").get_function_concurrency(FunctionName="relay-lifecycle")
    assert held["ReservedConcurrentExecutions"] == 0

    done = down(fresh, stop="worker")
    assert done.code == 3, done.output
    assert (fresh.rule_state(), fresh.machine_state()) == ("DISABLED", "stopped")
    assert (fresh.table_protected(), fresh.pool_protection()) == (True, "ACTIVE")
    assert all(versions(moto, b) for b in all_buckets.values())

    machine = fresh.output("worker_instance_id")
    done = down(fresh, stop="protections")
    assert done.code == 3, done.output
    assert fresh.machine_state() == "stopped"
    assert (fresh.table_protected(), fresh.pool_protection()) == (False, "INACTIVE")
    pool = fresh.inventory().one("aws_cognito_user_pool", "main")
    assert pool is not None
    kept = moto.client("cognito-idp").describe_user_pool(UserPoolId=pool.id)["UserPool"]
    assert kept["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert all(versions(moto, b) for b in all_buckets.values())
    assert fresh.marker_versions() == 1

    moto.hold("dynamodb:UpdateTable")
    terminal = Terminal(fresh.sandbox, [*READ_ARGS, *CONFIRM], "emptied", command="down")
    try:
        terminal.wait_for("Stopping the worker")
        moto.wait_held("dynamodb:UpdateTable")
        moto.client("ec2").start_instances(InstanceIds=[machine])
        assert fresh.machine_state() == "running"
    finally:
        moto.release("dynamodb:UpdateTable")
    done = terminal.finish()
    assert done.code == 3, done.output
    assert fresh.machine_state() == "stopped"
    assert [versions(moto, b) for b in all_buckets.values()] == [0] * len(all_buckets)
    assert fresh.marker_versions() == 2
    assert left(moto)["tables"]

    moto.client("ec2").start_instances(InstanceIds=[machine])
    done = down(fresh, stop="plan")
    assert done.code == 3, done.output
    assert "Removing " in done.output
    assert fresh.machine_state() == "stopped"
    assert left(moto)["tables"]
    assert left(moto)["functions"]

    terminal = Terminal(fresh.sandbox, READ_ARGS, command="down")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    terminal.send(ACCOUNT)
    final = terminal.finish()
    assert final.code == 0, final.output[-3000:]
    assert "Removed the platform from account" in final.output
    assert fresh.marker_versions() == 2
    assert not settings.removal_started(moto.client("s3"), STATE_BUCKET, ACCOUNT)
    gone = left(moto)
    assert {k: v for k, v in gone.items() if k != "topics"} == {
        "tables": [],
        "pools": [],
        "functions": [],
        "buckets": [],
        "distributions": [],
        "roles": [],
        "instances": [],
        "parameters": [],
    }
    assert gone["topics"] == []
    assert fresh.state()["resources"] == []
    assert moto.client("s3").head_bucket(Bucket=STATE_BUCKET)

    moto.forget_calls()
    again = down(fresh)
    assert again.code == 0, again.output[-3000:]
    assert "Nothing is left in the platform's state." in again.output
    assert fresh.marker_versions() == 2
    assert moto.writes() == []


def test_a_profile_that_changes_between_two_groups_stops_the_run_and_says_what_was_done(
    fresh: Installed,
) -> None:
    moto = fresh.moto
    moto.beats = False
    moto.hold("events:DisableRule")
    terminal = Terminal(fresh.sandbox, [*READ_ARGS, *CONFIRM], command="down")
    try:
        terminal.wait_for("Turning off the schedule")
        moto.wait_held("events:DisableRule")
        with fresh.in_account("210987654321") as other:
            moto.forget_calls()
            moto.release("events:DisableRule")
            done = terminal.finish()
            theirs = [c for c in moto.calls() if c["key"] == other]
    finally:
        moto.release("events:DisableRule")
    assert done.code == 1, done.output
    assert "The profile now answers as account 210987654321" in done.output
    assert (
        "So far I have written the removal marker, turned off the schedule and held the "
        "lifecycle function, and I stopped there."
    ) in done.output
    assert "I changed nothing" not in done.output.split("The profile now answers")[1]
    assert fresh.marker_versions() == 1
    assert fresh.machine_state() == "running"
    assert fresh.rule_state() == "DISABLED"
    assert [c for c in theirs if is_write(c)] == []
    assert {c["action"] for c in theirs} <= {"sts:GetCallerIdentity"}
    held = moto.client("lambda").get_function_concurrency(FunctionName="relay-lifecycle")
    assert held["ReservedConcurrentExecutions"] == 0


def test_a_failed_lift_leaves_every_file_and_a_cancel_undoes_what_was_done_until_deleting_began(
    fresh: Installed,
) -> None:
    moto = fresh.moto
    moto.beats = False
    all_buckets = names(fresh)
    moto.deny("dynamodb:UpdateTable")
    try:
        failed = down(fresh)
    finally:
        moto.allow("dynamodb:UpdateTable")
    assert failed.code == 1, failed.output
    assert "DynamoDB would not change the deletion protection" in failed.output
    assert "No file has been deleted." in failed.output
    assert "So far I have written the removal marker, turned off the schedule and held the" in (
        failed.output
    )
    assert all(versions(moto, b) for b in all_buckets.values())
    assert fresh.marker_versions() == 1
    assert (fresh.rule_state(), fresh.machine_state()) == ("DISABLED", "stopped")

    status = run_without_terminal(fresh.sandbox, READ_ARGS, command="status")
    assert status.code == 3, status.output
    assert (
        "A removal of this install is half done. Run `uv run relay-cloud down` to finish it, "
        "or `uv run relay-cloud down --cancel` to undo it."
    ) in status.output

    cancelled = down(fresh, "--cancel")
    assert cancelled.code == 0, cancelled.output
    assert "Cancelled. The removal marker is gone, the schedule that wakes the worker is on" in (
        cancelled.output
    )
    assert not settings.removal_started(moto.client("s3"), STATE_BUCKET, ACCOUNT)
    assert fresh.rule_state() == "ENABLED"
    assert (fresh.table_protected(), fresh.pool_protection()) == (True, "ACTIVE")
    assert "ReservedConcurrentExecutions" not in moto.client("lambda").get_function_concurrency(
        FunctionName="relay-lifecycle"
    )
    assert all(versions(moto, b) for b in all_buckets.values())
    pool = fresh.inventory().one("aws_cognito_user_pool", "main")
    assert pool is not None
    kept = moto.client("cognito-idp").describe_user_pool(UserPoolId=pool.id)["UserPool"]
    assert kept["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    nothing = down(fresh, "--cancel")
    assert nothing.code == 1, nothing.output
    assert "No removal of this install has begun, so there is nothing to cancel." in nothing.output

    began = down(fresh, stop="emptied")
    assert began.code == 3, began.output
    assert [versions(moto, b) for b in all_buckets.values()] == [0] * len(all_buckets)
    moto.forget_calls()
    refused = down(fresh, "--cancel")
    assert refused.code == 1, refused.output
    assert "so the removal can no longer be cancelled" in refused.output
    assert "Run `uv run relay-cloud down` to finish it." in refused.output
    assert moto.writes() == []
    assert fresh.rule_state() == "DISABLED"
    again = run_without_terminal(fresh.sandbox, READ_ARGS, command="status")
    assert (
        again.output.strip()
        == "A removal of this install is half done. Run `uv run relay-cloud down` to finish it."
    )

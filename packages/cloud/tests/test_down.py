"""`down` on an install the real `up` made: the real command, real OpenTofu, the stand-in.

The first test removes an install and cuts the command after every step, then runs it again, and
says what each cut leaves. The stand-in models the table's and the pool's deletion protection and a
bucket that is not empty, so a destroy that skipped the steps before it would fail here."""

import pytest
from an_install import READ_ARGS, STATE_BUCKET, Installed, install
from botocore.exceptions import ClientError

from aws_sandbox import REGION
from stand_in_world import ACCOUNT, Moto, Terminal, is_write

pytestmark = pytest.mark.tofu

from down_world import CONFIRM, down, left, names, pool_settings, seed, versions  # noqa: E402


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
    pool_id = fresh.inventory().one("aws_cognito_user_pool", "main").id  # type: ignore[union-attr]
    pool_before = pool_settings(moto, pool_id)
    assert pool_before["sent"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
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
    assert fresh.marker() is not None
    assert not fresh.marker().deleting_since  # type: ignore[union-attr]
    assert (fresh.rule_state(), fresh.machine_state()) == ("ENABLED", "running")
    assert (fresh.table_protected(), fresh.pool_protection()) == (True, "ACTIVE")
    assert all(versions(moto, b) for b in all_buckets.values())

    done = down(fresh, stop="rule")
    assert done.code == 3, done.output
    assert "A removal of this install began on" in done.output
    assert fresh.marker() is not None
    assert not fresh.marker().deleting_since  # type: ignore[union-attr]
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
    assert pool_settings(moto, pool_id) == pool_before
    assert all(versions(moto, b) for b in all_buckets.values())
    assert fresh.marker() is not None
    assert not fresh.marker().deleting_since  # type: ignore[union-attr]

    table = fresh.inventory().attribute("aws_dynamodb_table", "main", "name")
    moto.client("dynamodb").update_table(TableName=table, DeletionProtectionEnabled=True)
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
    assert fresh.marker() is not None
    assert fresh.marker().deleting_since  # type: ignore[union-attr]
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
    assert final.output.count("Removed. I checked") == 1
    assert "found nothing left." in final.output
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
    with pytest.raises(ClientError):
        moto.client("s3").head_bucket(Bucket=STATE_BUCKET)

    moto.forget_calls()
    again = down(fresh)
    assert again.code == 1, again.output[-3000:]
    assert "there is no state bucket" in again.output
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
    assert fresh.marker() is not None
    assert not fresh.marker().deleting_since  # type: ignore[union-attr]
    assert fresh.machine_state() == "running"
    assert fresh.rule_state() == "DISABLED"
    assert [c for c in theirs if is_write(c)] == []
    assert {c["action"] for c in theirs} <= {"sts:GetCallerIdentity"}
    held = moto.client("lambda").get_function_concurrency(FunctionName="relay-lifecycle")
    assert held["ReservedConcurrentExecutions"] == 0

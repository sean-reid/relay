"""A removal that is cancelled, and killed, and run beside another: the real commands, real
OpenTofu, the stand-in.

`down --cancel` undoes nothing. It marks the removal cancelled, and `up` puts back what the removal
had turned off. Each install here is made once and used for several cases, which is possible
because `up` leaves it as it was before: every case ends by comparing the settings with those the
install began with, and the next case starts from them."""

import json
from typing import Any

import pytest
from an_install import ARGS, READ_ARGS, STATE_BUCKET, Installed, install
from down_world import CONFIRM, down, names, seed, versions

from relay_cloud import settings
from stand_in_world import ACCOUNT, Moto, Result, Terminal, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

FUNCTION = "relay-lifecycle"
KILLS = (
    ("events:DisableRule", "Turning off the schedule"),
    ("lambda:PutFunctionConcurrency", "Turning off the schedule"),
    ("ec2:StopInstances", "Stopping the worker"),
    ("cognito-idp:UpdateUserPool", "Stopping the worker"),
)


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    installed = install(stand_in_server, tmp_path_factory.mktemp("cancel"))
    seed(installed)
    stand_in_server.beats = False
    return installed


def settings_of(installed: Installed) -> dict[str, Any]:
    """Every setting a removal turns off and `up` must put back."""
    moto = installed.moto
    held = moto.client("lambda").get_function_concurrency(FunctionName=FUNCTION)
    pool = installed.inventory().one("aws_cognito_user_pool", "main")
    assert pool is not None
    idp = moto.client("cognito-idp")
    found = idp.describe_user_pool(UserPoolId=pool.id)["UserPool"]
    mfa = idp.get_user_pool_mfa_config(UserPoolId=pool.id)
    return {
        "rule": installed.rule_state(),
        "concurrency": held.get("ReservedConcurrentExecutions"),
        "table": installed.table_protected(),
        "pool protection": found.get("DeletionProtection"),
        "sign-up": found["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"],
        "multi-factor": found.get("MfaConfiguration"),
        "authenticator app": mfa.get("SoftwareTokenMfaConfiguration"),
        "password policy": found["Policies"]["PasswordPolicy"],
    }


def kill_at(installed: Installed, action: str, args: list[str], *, after: str) -> None:
    """Runs down, holds it at the call, and kills it with SIGKILL there: the call is dropped
    unprocessed, as when a machine dies as it sends it."""
    moto = installed.moto
    moto.hold(action)
    terminal = Terminal(installed.sandbox, [*args, *CONFIRM], None, command="down")
    try:
        terminal.wait_for(after)
        moto.wait_held(action)
        terminal.process.kill()
    finally:
        moto.release(action, abandon=True)
    terminal.finish()


def up(installed: Installed) -> Result:
    return run_with_yes(installed.sandbox, ARGS)


@pytest.mark.parametrize(("action", "after"), KILLS)
def test_killed_at_each_group_then_cancelled_and_set_up_again_every_setting_is_as_it_was(
    shared: Installed, action: str, after: str
) -> None:
    moto = shared.moto
    before = settings_of(shared)
    kill_at(shared, action, READ_ARGS, after=after)
    assert shared.marker() is not None
    half = run_without_terminal(shared.sandbox, READ_ARGS, command="status")
    assert half.code == 3, half.output
    assert "or `uv run relay-cloud down --cancel` to cancel it." in half.output

    moto.forget_calls()
    said = down(shared, "--cancel")
    assert said.code == 0, said.output
    assert said.output.strip() == (
        "Cancelled. Nothing was deleted, and the removal is cancelled. The schedule that wakes "
        "the worker, the lifecycle function, the worker and the deletion protections may still "
        "be turned off. Run `uv run relay-cloud up` to put back what the removal had turned off."
    )
    assert all(versions(moto, b) for b in names(shared).values())
    moto.forget_calls()
    again = down(shared, "--cancel")
    assert again.code == 0, again.output
    assert again.output.strip() == (
        "The removal is already cancelled. Nothing was deleted. Run `uv run relay-cloud up` to "
        "put back what the removal had turned off."
    )
    assert moto.writes() == []
    cancelled = run_without_terminal(shared.sandbox, READ_ARGS, command="status")
    assert cancelled.code == 3, cancelled.output
    assert "was cancelled on" in cancelled.output
    assert "Run `uv run relay-cloud up` to put back what it turned off." in cancelled.output

    changed = settings_of(shared) != before
    done = up(shared)
    assert done.code == 0, done.output[-3000:]
    assert ("That puts back what a cancelled removal turned off:" in done.output) is changed
    assert shared.marker() is None
    assert settings_of(shared) == before


def test_up_that_stops_before_its_apply_leaves_the_cancelled_marker_for_the_next_run(
    shared: Installed,
) -> None:
    before = settings_of(shared)
    kill_at(shared, "cognito-idp:UpdateUserPool", READ_ARGS, after="Stopping the worker")
    assert down(shared, "--cancel").code == 0
    refused = run_with_yes(shared.sandbox, ARGS, answer="no")
    assert refused.code == 1, refused.output
    assert shared.marker() is not None
    assert shared.marker().cancelled_at  # type: ignore[union-attr]
    done = up(shared)
    assert done.code == 0, done.output[-3000:]
    assert shared.marker() is None
    assert settings_of(shared) == before


def test_a_refused_lift_leaves_every_file_and_cancel_and_up_leave_the_install_as_it_was(
    shared: Installed,
) -> None:
    moto = shared.moto
    before = settings_of(shared)
    buckets = names(shared)
    moto.deny("dynamodb:UpdateTable")
    try:
        failed = down(shared)
    finally:
        moto.allow("dynamodb:UpdateTable")
    assert failed.code == 1, failed.output
    assert "DynamoDB would not change the deletion protection" in failed.output
    assert "No file has been deleted." in failed.output
    assert all(versions(moto, b) for b in buckets.values())

    moto.refuse_settings("cognito-idp:UpdateUserPool")
    try:
        failed = down(shared)
    finally:
        moto.accept_settings("cognito-idp:UpdateUserPool")
    assert failed.code == 1, failed.output
    assert "Cognito refused the settings I sent back for the user pool" in failed.output
    assert "Nothing in the pool changed." in failed.output
    assert "lifted the deletion protection on the table relay-main" in failed.output
    assert "No file has been deleted." in failed.output
    assert all(versions(moto, b) for b in buckets.values())
    assert shared.pool_protection() == "ACTIVE"

    assert down(shared, "--cancel").code == 0
    assert up(shared).code == 0
    assert settings_of(shared) == before


def started(installed: Installed, args: list[str], stop: str | None = None) -> Terminal:
    return Terminal(installed.sandbox, [*args, *CONFIRM], stop, command="down")


def test_a_cancel_and_a_down_race_in_both_orders_and_two_downs_after_deleting_began_leave_one(
    shared: Installed,
) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    buckets = names(shared)

    # Killed in three groups in turn, a down is carried on by the next one.
    for action, after in (
        ("events:DisableRule", "Turning off the schedule"),
        ("ec2:StopInstances", "Stopping the worker"),
        ("dynamodb:UpdateTable", "Stopping the worker"),
    ):
        kill_at(shared, action, READ_ARGS, after=after)
        assert shared.marker() is not None

    # A cancel that lands first stops a down that was about to go on.
    assert down(shared, stop="marker").code == 3
    moto.hold("s3:PutMarker", key)
    first = started(shared, READ_ARGS)
    try:
        first.wait_for("Marking the removal as started.")
        moto.wait_held("s3:PutMarker")
        cancelled = run_without_terminal(
            shared.sandbox, [*other, *CONFIRM, "--cancel"], command="down"
        )
        assert cancelled.code == 0, cancelled.output
    finally:
        moto.release("s3:PutMarker")
    stopped = first.finish()
    assert stopped.code == 1, stopped.output
    assert "The removal was cancelled while I was working, so I stopped. I changed nothing." in (
        stopped.output
    )
    assert "Run `uv run relay-cloud up` to put back what was turned off" in stopped.output
    assert all(versions(moto, b) for b in buckets.values())

    # A down on a cancelled marker starts over, after the screen and the number.
    started_over = down(shared, stop="rule")
    assert started_over.code == 3, started_over.output
    assert "A removal of this install was cancelled on" in started_over.output
    assert "This run starts a new one." in started_over.output
    held = shared.marker()
    assert held is not None
    assert held.cancelled_at == ""

    # A down that has claimed deleting beats a cancel that comes later.
    began = down(shared, stop="emptied")
    assert began.code == 3, began.output
    refused = down(shared, "--cancel")
    assert refused.code == 1, refused.output
    assert "so the removal can no longer be cancelled" in refused.output
    assert "Run `uv run relay-cloud down` to finish it. I changed nothing." in refused.output

    # Two downs after deleting began: the run whose write lands first at each group goes on.
    moto.hold("s3:PutMarker", key)
    loser = started(shared, READ_ARGS)
    try:
        loser.wait_for("Marking the removal as started.")
        moto.wait_held("s3:PutMarker")
        winner = run_without_terminal(
            shared.sandbox,
            [*other, *CONFIRM],
            stop_after="plan",
            command="down",
        )
    finally:
        moto.release("s3:PutMarker")
    done = loser.finish()
    assert winner.code == 3, winner.output
    assert done.code == 1, done.output
    assert (
        "Another run of down wrote the removal marker first, so I stopped, and that run goes on."
        in (done.output)
    )
    assert "Run `uv run relay-cloud down` again to finish whatever it leaves." in done.output

    finished = down(shared)
    assert finished.code == 0, finished.output[-3000:]
    assert shared.marker() is None
    assert (
        json.loads(
            moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=settings.STATE_KEY)["Body"].read()
        )["resources"]
        == []
    )
    assert ACCOUNT

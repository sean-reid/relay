"""A removal that is cancelled, and killed, and run beside another: the real commands, real
OpenTofu, the stand-in.

`down --cancel` undoes nothing. It marks the removal cancelled, and `up` puts back what the removal
had turned off. Each install here is made once and used for several cases, which is possible
because `up` leaves it as it was before: every case ends by comparing the settings with those the
install began with, and the next case starts from them."""

import pytest
from an_install import ARGS, READ_ARGS, Installed, install
from down_world import down, kill_at, names, seed, settings_of, versions

from stand_in_world import Moto, Result, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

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

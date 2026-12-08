"""A removal that is killed, that loses its credentials, and that is run beside another, until it
is finished: the real commands, real OpenTofu, the stand-in."""

import pytest
from an_install import ARGS, READ_ARGS, STATE_BUCKET, Installed, install
from botocore.exceptions import ClientError
from down_world import (
    CONFIRM,
    down,
    kill_at,
    names,
    second,
    seed,
    settings_of,
    started,
    versions,
)

from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    installed = install(stand_in_server, tmp_path_factory.mktemp("race"))
    seed(installed)
    stand_in_server.beats = False
    return installed


def test_credentials_that_stop_working_midway_say_what_was_done_and_not_that_nothing_was(
    shared: Installed,
) -> None:
    moto = shared.moto
    before = settings_of(shared)
    moto.hold("events:DisableRule")
    first = started(shared, READ_ARGS)
    try:
        first.wait_for("Turning off the schedule")
        moto.wait_held("events:DisableRule")
        moto.deny("sts:GetCallerIdentity")
    finally:
        moto.release("events:DisableRule")
    done = first.finish()
    moto.allow("sts:GetCallerIdentity")
    assert done.code == 1, done.output
    assert "AWS stopped accepting this profile (AccessDenied)." in done.output
    assert (
        "So far I have written the removal marker, turned off the schedule and held the "
        "lifecycle function, and I stopped there. Some settings may be turned off. Sign in again and run me again."
    ) in done.output
    assert "I changed nothing" not in done.output.split("AWS stopped accepting")[1]
    assert down(shared, "--cancel").code == 0
    assert run_with_yes(shared.sandbox, ARGS).code == 0
    assert settings_of(shared) == before


def cancelled_while_held(shared: Installed, action: str, after: str) -> str:
    """A down held at one call after its check of the marker, a cancel landing from a second
    profile, then the call let through. The next check is the one that stops it."""
    moto = shared.moto
    other, key = shared.second_profile()
    before = settings_of(shared)
    moto.hold(action, key)
    first = started(shared, READ_ARGS)
    try:
        first.wait_for(after)
        moto.wait_held(action)
        assert second(shared, other, "--cancel").code == 0
    finally:
        moto.release(action)
    done = first.finish()
    assert done.code == 1, done.output
    assert "The removal was cancelled while I was working, so I stopped." in done.output
    assert "I changed nothing" not in done.output
    assert "Some settings may be turned off." in done.output
    assert "Run `uv run relay-cloud up` to put back what was turned off." in done.output
    restored = run_with_yes(shared.sandbox, ARGS)
    if shared.machine_state() == "stopped":
        assert restored.code == 1, restored.output
        assert "Then run me again and I'll look for the first beat." in restored.output
    else:
        assert restored.code == 0, restored.output
    assert settings_of(shared) == before
    moto.client("ec2").start_instances(InstanceIds=[shared.output("worker_instance_id")])
    return done.output


def test_a_cancel_after_the_check_of_the_rule_call_says_settings_may_be_off(
    shared: Installed,
) -> None:
    cancelled_while_held(shared, "events:DisableRule", "Turning off the schedule")


def test_a_cancel_between_the_two_stops_of_the_worker_says_settings_may_be_off(
    shared: Installed,
) -> None:
    cancelled_while_held(shared, "ec2:StopInstances", "Stopping the worker")


def test_killed_in_three_groups_a_down_is_carried_on_and_two_downs_leave_one_to_finish(
    shared: Installed,
) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    buckets = names(shared)

    for action, after in (
        ("events:DisableRule", "Turning off the schedule"),
        ("ec2:StopInstances", "Stopping the worker"),
        ("dynamodb:UpdateTable", "Stopping the worker"),
    ):
        kill_at(shared, action, READ_ARGS, after=after)
        assert shared.marker() is not None

    # A down that has claimed deleting beats a cancel that comes later.
    began = down(shared, stop="emptied")
    assert began.code == 3, began.output
    assert shared.marker().deleting_since  # type: ignore[union-attr]
    refused = down(shared, "--cancel")
    assert refused.code == 1, refused.output
    assert "so the removal can no longer be cancelled" in refused.output
    assert "Run `uv run relay-cloud down` to finish it. I changed nothing." in refused.output
    assert not any(versions(moto, b) for b in buckets.values())

    # Two downs after deleting began: the run whose write lands first at each group goes on.
    moto.hold("s3:PutMarker", key)
    loser = started(shared, READ_ARGS)
    try:
        loser.wait_for("Marking the removal as started.")
        moto.wait_held("s3:PutMarker")
        winner = second(shared, other, stop="plan")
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
    assert finished.output.count("Removed. I checked") == 1
    with pytest.raises(ClientError):
        moto.client("s3").head_bucket(Bucket=STATE_BUCKET)
    again = run_without_terminal(shared.sandbox, [*READ_ARGS, *CONFIRM], command="down")
    assert again.code == 1
    assert "Removed. I checked" not in again.output

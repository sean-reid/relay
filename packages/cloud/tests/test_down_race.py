"""A removal that loses its credentials, and one that is cancelled while it works: the real commands,
real OpenTofu, the stand-in."""

import pytest
from an_install import ARGS, READ_ARGS, Installed, install
from down_world import (
    down,
    second,
    seed,
    settings_of,
    started,
)

from stand_in_world import Moto, run_with_yes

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

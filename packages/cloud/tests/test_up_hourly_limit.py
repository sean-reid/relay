"""`up` with the token function's hourly limit: the flag on a first install and a later run."""

import pytest
from domain_world import (
    ARGS,
    FAST,
    HOST,
    clean,
    stored,
    up_issuing_at_the_app_step,
    variables,
    with_env,
)

from aws_sandbox import Sandbox
from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

FLAG = "--github-hourly-limit"


def applied(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(FunctionName="relay-github-token")
    return str(config["Environment"]["Variables"]["RELAY_BROKER_HOURLY_LIMIT"])


def test_a_bad_value_is_refused_before_anything_is_made(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    done = run_without_terminal(sandbox, [*ARGS, FLAG, "61"])
    assert done.code == 1, done.output
    assert "is not a whole number from 1 to 60" in done.output
    assert "I changed nothing." in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []
    assert not (sandbox.home / ".relay").exists()


def test_the_limit_is_shown_planned_stored_applied_kept_and_set_back(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_with_yes(sandbox, [*ARGS, FLAG, "25"])
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    assert "Token limit: 25 an hour, from 10." in out.split("Type yes to go ahead")[0]
    assert variables(sandbox)["broker_hourly_limit"] == 25
    assert stored(moto)["broker_hourly_limit"] == 25
    assert applied(moto) == "25"

    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change: relay is already set up at" in again.output
    assert variables(sandbox)["broker_hourly_limit"] == 25
    assert stored(moto)["broker_hourly_limit"] == 25
    assert applied(moto) == "25"

    back = run_with_yes(sandbox, [*ARGS, FLAG, "10"])
    assert back.code == 0, clean(back.output)[-3000:]
    assert "Token limit: 10 an hour, from 25." in clean(back.output)
    assert "broker_hourly_limit" not in variables(sandbox)
    assert "broker_hourly_limit" not in stored(moto)
    assert applied(moto) == "10"


def test_the_domain_steps_own_apply_keeps_a_stored_limit(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    done = up_issuing_at_the_app_step(
        moto, with_env(sandbox, **FAST), [*ARGS, "--dashboard-domain", HOST, FLAG, "25"]
    )
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    assert f"Applying the plan that serves the dashboard on {HOST}." in out
    assert variables(sandbox)["broker_hourly_limit"] == 25
    assert stored(moto)["broker_hourly_limit"] == 25
    assert applied(moto) == "25"


def test_declining_the_confirmation_leaves_the_stored_limit_as_it_was(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, [*ARGS, FLAG, "25"]).code == 0

    declined = run_with_yes(sandbox, [*ARGS, FLAG, "40"], answer="no")
    assert declined.code == 1, clean(declined.output)[-3000:]
    assert "Token limit: 40 an hour, from 25." in clean(declined.output)
    assert "You didn't type yes, so I changed nothing." in declined.output
    assert variables(sandbox)["broker_hourly_limit"] == 25
    assert stored(moto)["broker_hourly_limit"] == 25
    assert applied(moto) == "25"

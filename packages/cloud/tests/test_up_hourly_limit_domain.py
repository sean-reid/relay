"""`up` with a stored hourly limit and a dashboard host name: the go-live apply keeps the limit."""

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
from stand_in_world import Moto

pytestmark = pytest.mark.tofu


def applied(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(FunctionName="relay-github-token")
    return str(config["Environment"]["Variables"]["RELAY_BROKER_HOURLY_LIMIT"])


def test_the_domain_steps_own_apply_keeps_a_stored_limit(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    done = up_issuing_at_the_app_step(
        moto,
        with_env(sandbox, **FAST),
        [*ARGS, "--dashboard-domain", HOST, "--github-hourly-limit", "25"],
    )
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    assert f"Applying the plan that serves the dashboard on {HOST}." in out
    assert variables(sandbox)["broker_hourly_limit"] == 25
    assert stored(moto)["broker_hourly_limit"] == 25
    assert applied(moto) == "25"

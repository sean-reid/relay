"""A run that stops anywhere is carried on by the next one.

The stops are chained on one install: each run stops after the next step, so every stop is
followed by a run that carries on past it, and the last run finishes the job.
"""

import pytest
from install_checks import finished

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, run_with_yes

pytestmark = pytest.mark.tofu

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
STEPS = ["bucket", "packages", "settings", "secrets", "apply", "login", "dashboard", "env"]


def test_a_run_that_stops_after_each_step_is_carried_on_by_the_next_one(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    for step in STEPS:
        stopped = run_with_yes(sandbox, ARGS, stop_after=step)
        assert stopped.code == 3, f"after {step}: {stopped.output[-3000:]}"
        assert f"stopped after {step}" in stopped.output
        assert "I changed nothing" not in stopped.output
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-4000:]
    finished(moto, sandbox)
    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0
    assert "Nothing to change" in again.output

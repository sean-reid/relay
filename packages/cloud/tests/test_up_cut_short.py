"""A create that is cut short is finished by the next run, in place, and never replaced.

The stand-in holds or drops one answer so that the cut always lands inside the create, not by
timing. OpenTofu saves a resource whose create was interrupted as tainted, and its next plan
would delete and create it; the command plans as if it were whole and then untaints it.
"""

import time

import pytest
from cut_checks import (
    TABLE,
    TOPIC,
    finish_lines,
    one_of_everything,
    platform_state,
)

from aws_sandbox import REGION, Sandbox
from relay_cloud import states
from stand_in_world import (
    Moto,
    Terminal,
    run_with_yes,
    wait_until_only_held_creates_remain,
)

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
CASES = {
    "topic": ("sns:GetTopicAttributes", TOPIC, "aws_sns_topic."),
    "table": ("dynamodb:DescribeTable", TABLE, TABLE),
}


def wait_after(terminal: Terminal, marker: str, text: str, seconds: float = 300) -> None:
    deadline = time.monotonic() + seconds
    while text not in terminal.output.partition(marker)[2]:
        assert time.monotonic() < deadline, terminal.output[-2000:]
        terminal._read(0.2)


def test_creates_cut_short_by_ctrl_c_are_finished_in_place_by_the_next_run(
    world: tuple[Moto, Sandbox],
) -> None:
    """A topic, which is quick, and the table, which is slow, are held and cut in the same apply."""
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    for action, _, _ in CASES.values():
        moto.hold(action)
    terminal.send("yes")
    for action, _, _ in CASES.values():
        moto.wait_held(action)
    wait_until_only_held_creates_remain(terminal, tuple(held for _, _, held in CASES.values()))
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    terminal.send("\x03")
    terminal.wait_for("Stopping OpenTofu now")
    cut = terminal.finish()
    for action, _, _ in CASES.values():
        moto.release(action)
    assert cut.code == 130, cut.output[-3000:]
    tainted = states.tainted_names(platform_state(moto))
    for _, address, _ in CASES.values():
        assert address in tainted

    resumed = Terminal(sandbox, ARGS)
    resumed.wait_for("Type yes to go ahead")
    for _, address, _ in CASES.values():
        assert address in finish_lines(resumed.output)
    assert "which an earlier run left half made" in finish_lines(resumed.output)
    assert "0 to delete" in resumed.output
    resumed.send("yes")
    done = resumed.finish()
    assert done.code == 0, done.output[-4000:]
    one_of_everything(moto)


def test_the_first_ctrl_c_during_an_apply_lets_it_finish_and_stops_before_the_next_step(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for("Applying the plan.")
    wait_after(terminal, "Applying the plan.", ": Creating...")
    terminal.send("\x03")
    interrupted = terminal.finish()
    assert interrupted.code == 130, interrupted.output[-3000:]
    assert "Stopping an apply halfway is not safe" in interrupted.output
    assert "Stopping OpenTofu now" not in interrupted.output
    assert "Traceback" not in interrupted.output
    assert states.tainted_names(platform_state(moto)) == []
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    pool = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    assert moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"] == []
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-3000:]
    assert "Finish:" not in resumed.output
    one_of_everything(moto)

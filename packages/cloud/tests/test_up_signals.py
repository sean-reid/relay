"""A closed terminal or a SIGTERM during an apply lets the apply finish and save its state.

The command is given a pseudo-terminal and the stand-in holds one create, so the signal always
arrives while OpenTofu is in the middle of an apply.
"""

import signal
import time

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket, states
from stand_in_world import (
    ACCOUNT,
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
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
HELD = "sns:GetTopicAttributes"
TOPICS = "aws_sns_topic."


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def stop_during_a_held_create(world: tuple[Moto, Sandbox], how: str) -> int:
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    moto.hold(HELD)
    terminal.send("yes")
    moto.wait_held(HELD)
    wait_until_only_held_creates_remain(terminal, (TOPICS,))
    if how == "hangup":
        terminal.hangup()
    else:
        terminal.process.send_signal(signal.SIGTERM)
    time.sleep(2)
    assert terminal.process.poll() is None, "the command ended while the apply was still running"
    moto.release(HELD)
    return terminal.wait().code


def finished_and_saved(moto: Moto) -> None:
    assert states.tainted_names(platform_state(moto)) == []
    assert len(moto.client("sns").list_topics()["Topics"]) == 2
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    pool = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    assert moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"] == []


@pytest.mark.parametrize(("how", "code"), [("hangup", 129), ("sigterm", 143)])
def test_the_apply_finishes_and_is_saved_when_the_terminal_closes_or_sigterm_arrives(
    world: tuple[Moto, Sandbox], how: str, code: int
) -> None:
    moto, sandbox = world
    assert stop_during_a_held_create(world, how) == code
    finished_and_saved(moto)
    resumed = run_with_yes(sandbox, ARGS)
    assert resumed.code == 0, resumed.output[-3000:]
    assert "Finish:" not in resumed.output
    assert len(moto.client("sns").list_topics()["Topics"]) == 2
    assert states.tainted_names(platform_state(moto)) == []

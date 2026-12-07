"""What a second run does when the answers differ from the first."""

import pytest

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, Terminal, objects, run_with_yes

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


def test_an_in_place_update_is_shown_and_needs_a_yes(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    before = objects(moto)
    terminal = Terminal(sandbox, [*ARGS[:-1], "9"])
    terminal.wait_for("Type yes to go ahead")
    assert "0 to delete" in terminal.output
    assert "to update in place" in terminal.output
    assert "Month limit on model spend: $9" in terminal.output
    assert objects(moto) == before
    terminal.send("yes")
    assert terminal.finish().code == 0
    settings = moto.client("s3").list_buckets()["Buckets"]
    assert settings
    again = run_with_yes(sandbox, [*ARGS[:-1], "9"])
    assert "Nothing to change" in again.output


def test_a_plan_that_replaces_something_is_refused_and_nothing_moves(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    topic = moto.client("sns").list_topics()["Topics"][0]["TopicArn"]
    before = moto.client("sns").list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    other = ["--profile", "stand-in", "--region", REGION, "--email", "other@example.com"]
    done = run_with_yes(sandbox, other)
    assert done.code == 1, done.output[-3000:]
    assert "would delete or replace" in done.output
    assert "aws_sns_topic_subscription.owner_email" in done.output
    assert "Type yes" not in done.output
    after = moto.client("sns").list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    assert [s["Endpoint"] for s in after] == [s["Endpoint"] for s in before]


def test_a_different_env_file_is_left_alone(world: tuple[Moto, Sandbox]) -> None:
    _, sandbox = world
    env = sandbox.home / ".relay" / "env"
    env.parent.mkdir(mode=0o700)
    env.write_text("RELAY_API_URL=https://other.example.com\n")
    env.chmod(0o600)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]
    assert env.read_text() == "RELAY_API_URL=https://other.example.com\n"
    beside = env.with_name("env.relay")
    assert beside.read_text().startswith("RELAY_API_URL=https://")
    assert "left it alone" in done.output


def test_a_terminal_is_asked_for_what_the_flags_left_out(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ["--profile", "stand-in", "--region", REGION])
    terminal.wait_for("Your email address")
    terminal.send("not an address")
    terminal.wait_for("That is not valid")
    terminal.send("owner@example.com")
    terminal.wait_for("Monthly limit on model spend, in USD [5]")
    terminal.send("")
    terminal.wait_for("Type yes to go ahead")
    assert "Month limit on model spend: $5" in terminal.output
    terminal.send("no")
    assert terminal.finish().code == 1
    assert moto.client("s3").list_buckets()["Buckets"] == []

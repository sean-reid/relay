"""What the owner sees while the worker's first boot goes badly, and when it comes right.

The stand-in boots no machine, so the worker's beat is written by the test, with the store's own
writer, or not written at all."""

import dataclasses
from typing import Any

import pytest

from aws_sandbox import REGION, Sandbox, make_sandbox
from stand_in_world import Moto, Result, Terminal, require_programs, run_with_yes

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


@dataclasses.dataclass
class Parked:
    moto: Moto
    sandbox: Sandbox
    first: Result


def instance_of(moto: Moto) -> dict[str, Any]:
    (found,) = [
        i
        for r in moto.client("ec2").describe_instances()["Reservations"]
        for i in r["Instances"]
        if i["State"]["Name"] != "terminated"
    ]
    return dict(found)


@pytest.fixture(scope="module")
def parked(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Parked:
    """An install whose machine never beats, run with a wait of a few seconds."""
    require_programs()
    stand_in_server.reset()
    stand_in_server.beats = False
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("boot") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    short = dataclasses.replace(
        sandbox, env={**sandbox.env, "RELAY_TEST_BEAT_WAIT": "4", "RELAY_TEST_BEAT_POLL": "1"}
    )
    return Parked(stand_in_server, sandbox, run_with_yes(short, ARGS))


def test_a_machine_that_stays_silent_is_reported_and_left_running(parked: Parked) -> None:
    done = parked.first
    assert done.code == 1, done.output[-3000:]
    assert "Waiting for the worker's first beat, for up to 0 minutes" in done.output
    assert "is running but has not beaten in 0 minutes" in done.output
    assert "aws ec2 get-console-output" in done.output
    assert "aws ssm start-session" not in done.output
    assert instance_of(parked.moto)["State"]["Name"] == "running"


def test_ctrl_c_while_waiting_is_safe_and_says_how_to_look_again(parked: Parked) -> None:
    terminal = Terminal(parked.sandbox, ARGS)
    terminal.wait_for("Waiting for the worker's first beat, for up to 60 minutes")
    assert "Ctrl-C is safe: nothing is undone" in terminal.output
    terminal.send("\x03")
    done = terminal.finish()
    assert done.code == 130, done.output[-3000:]
    assert "Stopped waiting. The machine keeps starting up. Run me again to look at it again" in (
        done.output
    )
    assert instance_of(parked.moto)["State"]["Name"] == "running"


def test_a_machine_that_powered_off_without_a_beat_is_a_failed_first_boot(parked: Parked) -> None:
    moto = parked.moto
    machine = instance_of(moto)["InstanceId"]
    moto.client("ec2").stop_instances(InstanceIds=[machine])
    done = run_with_yes(parked.sandbox, ARGS)
    assert done.code == 1, done.output[-3000:]
    assert f"The worker machine {machine} is stopped and has not beaten since" in done.output
    assert "I can't tell which from here" in done.output
    assert f"aws ec2 get-console-output --instance-id {machine} --latest" in done.output
    assert "--profile stand-in --region us-west-2" in done.output
    assert f"aws ec2 start-instances --instance-ids {machine}" in done.output
    assert "bootstrap.sh" not in done.output
    assert "Nothing to change" in done.output


def test_once_the_machine_is_started_and_beats_the_next_run_finishes(parked: Parked) -> None:
    moto = parked.moto
    machine = instance_of(moto)["InstanceId"]
    moto.client("ec2").start_instances(InstanceIds=[machine])
    terminal = Terminal(parked.sandbox, ARGS)
    terminal.wait_for("Waiting for the worker's first beat")
    moto.beats = True
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
    assert "Worker: the first beat came at" in done.output


def test_a_run_killed_during_the_wait_is_finished_by_the_next_run(parked: Parked) -> None:
    moto = parked.moto
    machine = instance_of(moto)["InstanceId"]
    ec2 = moto.client("ec2")
    ec2.stop_instances(InstanceIds=[machine])
    ec2.start_instances(InstanceIds=[machine])
    moto.beats = False
    terminal = Terminal(parked.sandbox, ARGS)
    terminal.wait_for("Waiting for the worker's first beat")
    terminal.process.kill()
    killed = terminal.finish()
    assert killed.code != 0
    resumed = Terminal(parked.sandbox, ARGS)
    resumed.wait_for("Waiting for the worker's first beat")
    moto.beats = True
    done = resumed.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Worker: the first beat came at" in done.output

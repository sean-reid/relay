"""What the owner sees while the worker's first boot goes badly, and when it comes right.

The stand-in boots no machine, so the worker's beat is written by the test, with the store's own
writer, or not written at all. The install is a fresh one on an empty account whose machine never
beats. It is also the one fresh install that is finished after a cut at the key, and that finds
the GitHub App's pair already stored before its first apply."""

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from app_github import App, FakeGitHub
from app_step import ID, KEY, LIST, owner_box, parameter
from stand_in_state import build_once, without_key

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
KEY_PARAMETER = "/relay/secrets/provider-api-key"


@dataclasses.dataclass
class Parked:
    moto: Moto
    sandbox: Sandbox
    first: Result
    screen: str
    cut: Result
    github: FakeGitHub
    app: App


def instance_of(moto: Moto) -> dict[str, Any]:
    (found,) = [
        i
        for r in moto.client("ec2").describe_instances()["Reservations"]
        for i in r["Instances"]
        if i["State"]["Name"] != "terminated"
    ]
    return dict(found)


@pytest.fixture(scope="module")
def parked(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Parked]:
    """A fresh install of an empty account with the App's pair already stored, cut after the key
    is stored, then finished by a run that asks for no key, with a wait of a few seconds for a
    machine that never beats."""
    require_programs()
    build_once()
    moto = stand_in_server
    moto.reset()
    moto.beats = False
    iam = moto.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("boot") / "home", moto.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    sandbox.env["RELAY_TEST_BEAT_POLL"] = "1"
    github = FakeGitHub()
    try:
        app = github.make_app("kept-app")
        github.install(app, "owner", ["owner/one"])
        ssm = moto.client("ssm")
        ssm.put_parameter(Name=ID, Value=str(app.app_id), Type="SecureString")
        ssm.put_parameter(Name=KEY, Value=app.pem, Type="SecureString")
        cut = run_with_yes(sandbox, ARGS, stop_after="secrets")
        assert cut.code == 3, cut.output[-3000:]
        assert moto.client("lambda").list_functions()["Functions"] == []
        owner = owner_box(sandbox, github, None)
        short = without_key(owner)
        short = dataclasses.replace(short, env={**short.env, "RELAY_TEST_BEAT_WAIT": "4"})
        terminal = Terminal(short, [*ARGS, "--github-allow", "all"])
        terminal.wait_for("Type yes to go ahead")
        screen = terminal.output
        terminal.send("yes")
        first = terminal.finish()
        yield Parked(moto, owner, first, screen, cut, github, app)
    finally:
        github.stop()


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
    assert "uv run agentctl login" in done.output.split("Stopped waiting.")[1]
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
    moto.beats = False
    ec2.stop_instances(InstanceIds=[machine])
    ec2.start_instances(InstanceIds=[machine])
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


def test_a_cut_after_the_key_is_stored_is_finished_without_asking_again(parked: Parked) -> None:
    moto = parked.moto
    assert "Model provider API key" not in parked.first.output
    assert "Provider key: the one already at" in parked.screen
    found = moto.client("ssm").get_parameter(Name=KEY_PARAMETER, WithDecryption=True)["Parameter"]
    assert found["Version"] == 1
    names = [f["FunctionName"] for f in moto.client("lambda").list_functions()["Functions"]]
    assert "relay-lifecycle" in names
    assert instance_of(moto)["InstanceType"] == "t4g.large"


def test_an_app_pair_stored_before_the_first_apply_is_reused(parked: Parked) -> None:
    assert "GitHub App: its id and key are already stored." in parked.screen
    assert "The GitHub App 'kept-app' is already set up, so I left it alone." in parked.first.output
    assert "I won't touch it" not in parked.first.output
    assert parked.github.conversions == 0
    assert parameter(parked.moto, KEY) == parked.app.pem
    assert parameter(parked.moto, LIST) == "owner/one"

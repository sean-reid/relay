"""A fresh install with the worker, and everything true of it afterwards.

The first test installs for real, answering the key's hidden prompt. The rest start from that
install and leave it as they found it."""

import base64
import dataclasses
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from github_stand_in import shared_github

from aws_sandbox import PROVIDER_KEY, REGION, Sandbox, make_sandbox
from relay_cloud import bucket
from stand_in_world import (
    ACCOUNT,
    Moto,
    Result,
    Terminal,
    objects,
    require_programs,
    run_with_yes,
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
PARAMETER = "/relay/secrets/provider-api-key"
NEW_KEY = "sk-new-0123456789abcdefghijklmnopqrstuvwxyzABCDEF"


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    first: Result
    screen: str


def head() -> str:
    root = Path(__file__).resolve().parents[3]
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def without_key(sandbox: Sandbox) -> Sandbox:
    """The environment of someone who has not named a variable, so the command must ask."""
    env = {k: v for k, v in sandbox.env.items() if not k.startswith("RELAY_TEST_KEY")}
    env.pop("RELAY_TEST_PROVIDER_KEY")
    return dataclasses.replace(sandbox, env=env)


def key_parameter(moto: Moto) -> dict[str, object]:
    ssm = moto.client("ssm")
    found = ssm.get_parameter(Name=PARAMETER, WithDecryption=True)["Parameter"]
    return {"type": found["Type"], "value": found["Value"], "version": found["Version"]}


@pytest.fixture(scope="module")
def installed(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("worker") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    sandbox.env["RELAY_TEST_BEAT_POLL"] = "1"
    stand_in_server.beats = False
    terminal = Terminal(without_key(sandbox), ARGS)
    terminal.wait_for("Model provider API key (hidden)")
    terminal.send(PROVIDER_KEY)
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output
    with pytest.raises(Exception, match=r"ParameterNotFound"):
        key_parameter(stand_in_server)
    terminal.send("yes")
    terminal.wait_for("Waiting for the worker's first beat")
    terminal.wait_for("the machine is running; no beat yet")
    stand_in_server.beats = True
    return Installed(stand_in_server, sandbox, terminal.finish(), screen)


def test_the_screen_before_the_yes_says_what_it_will_do_and_what_it_costs(
    installed: Installed,
) -> None:
    screen = installed.screen
    assert PROVIDER_KEY not in screen
    assert (
        "Worker machine: a t4g.large (2 vCPU, 8 GB) in us-west-2a, with a 64 GB data volume"
        in screen
    )
    assert f"installing release {head()[:12]} of github.com/sean-reid/relay main" in screen
    assert "Quota: this account allows" in screen
    assert "Worker, while awake: $0.0722 an hour" in screen
    assert "Worker, while stopped: $5.76 a month" in screen
    assert "AWS list prices for us-west-2, as of 3 December 2026" in screen
    assert (
        "Provider key: after you type yes I store it at /relay/secrets/provider-api-key" in screen
    )
    assert "starts when a run needs it" in screen
    assert "AWS budget: $20 a month for the whole account, not only relay" in screen
    assert "Token function package: upload it" in screen
    assert "2 SNS subscriptions to confirm" in screen
    assert "0 to delete" in screen


def test_a_fresh_install_makes_the_worker_and_waits_for_its_first_beat(
    installed: Installed,
) -> None:
    done = installed.first
    assert done.code == 0, done.output[-4000:]
    assert "Waiting for the worker's first beat, for up to 60 minutes" in done.output
    assert "Ctrl-C is safe" in done.output
    assert "Worker: the first beat came at" in done.output
    ec2, moto = installed.moto.client("ec2"), installed.moto
    (machine,) = [
        i
        for r in ec2.describe_instances()["Reservations"]
        for i in r["Instances"]
        if i["State"]["Name"] == "running"
    ]
    assert machine["InstanceType"] == "t4g.large"
    assert machine["Placement"]["AvailabilityZone"] == "us-west-2a"
    data = base64.b64decode(
        ec2.describe_instance_attribute(InstanceId=machine["InstanceId"], Attribute="userData")[
            "UserData"
        ]["Value"]
    ).decode()
    assert data.startswith("#!/bin/bash\nshutdown -P +45\n")
    assert f"RELAY_RELEASE=%s\\nRELAY_DATA_VOLUME_ID=%s\\n' {head()} vol-" in data
    assert "systemctl enable relay-first-boot.service" in data
    assert "fetch --quiet --depth 1" in data
    (volume,) = ec2.describe_volumes()["Volumes"][-1:]
    ssm = moto.client("ssm")
    assert ssm.get_parameter(Name="/relay/host/release")["Parameter"]["Value"] == head()
    assert ssm.get_parameter(Name="/relay/config/month_limit_usd")["Parameter"]["Value"] == "5"
    rule = moto.client("events").describe_rule(Name="relay-lifecycle-schedule")
    assert rule["State"] == "ENABLED"
    assert volume["VolumeType"] in ("gp3", "gp2")


def test_the_token_function_comes_from_its_own_package(installed: Installed) -> None:
    moto = installed.moto
    keys = [o["Key"] for o in moto.client("s3").list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    broker_key = next(k for k in keys if k.startswith("artifacts/relay-broker-"))
    api_key = next(k for k in keys if k.startswith("artifacts/relay-api-"))
    lam, s3 = moto.client("lambda"), moto.client("s3")

    def sha(key: str) -> str:
        body = s3.get_object(Bucket=STATE_BUCKET, Key=key)["Body"].read()
        return base64.b64encode(hashlib.sha256(body).digest()).decode()

    token = lam.get_function_configuration(FunctionName="relay-github-token")
    assert token["Handler"] == "relay_broker.handler.handle"
    assert token["CodeSha256"] == sha(broker_key)
    for name in ("relay-api", "relay-lifecycle", "relay-notify"):
        assert lam.get_function_configuration(FunctionName=name)["CodeSha256"] == sha(api_key)
    assert sha(api_key) != sha(broker_key)
    live = lam.get_function_configuration(FunctionName="relay-api", Qualifier="live")
    assert live["Environment"]["Variables"]["RELAY_LIFECYCLE_FUNCTION"] == "relay-lifecycle"


def test_the_key_is_a_secure_string_and_is_nowhere_else(installed: Installed) -> None:
    moto, sandbox = installed.moto, installed.sandbox
    assert key_parameter(moto) == {"type": "SecureString", "value": PROVIDER_KEY, "version": 1}
    assert PROVIDER_KEY not in installed.first.output
    assert PROVIDER_KEY not in installed.screen
    found = [
        path
        for path in (sandbox.home / ".relay").rglob("*")
        if path.is_file() and PROVIDER_KEY.encode() in path.read_bytes()
    ]
    assert found == []
    s3 = moto.client("s3")
    for name in objects(moto):
        for entry in s3.list_objects_v2(Bucket=name).get("Contents", []):
            body = s3.get_object(Bucket=name, Key=entry["Key"])["Body"].read()
            assert PROVIDER_KEY.encode() not in body, (name, entry["Key"])
    settings = s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    assert json.loads(settings)["worker_zone"] == "us-west-2a"


def test_a_repeat_asks_for_no_key_and_changes_nothing(installed: Installed) -> None:
    before = objects(installed.moto)
    terminal = Terminal(without_key(installed.sandbox), ARGS)
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Model provider API key" not in done.output
    assert "Nothing to change" in done.output
    assert "Worker: it last beat at" in done.output
    assert objects(installed.moto) == before
    assert key_parameter(installed.moto)["version"] == 1


def test_a_new_checkout_does_not_change_the_release_of_a_worker_that_is_there(
    installed: Installed,
) -> None:
    moto = installed.moto
    s3 = moto.client("s3")
    kept = s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    old = "b" * 40
    stored = json.loads(kept) | {"worker_release": old}
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(stored))
    try:
        machines = moto.client("ec2").describe_instances()
        terminal = Terminal(without_key(installed.sandbox), ARGS)
        done = terminal.finish()
        assert done.code == 0, done.output[-3000:]
        assert "Nothing to change" in done.output
        assert (
            f"Worker: it keeps release {old[:12]}; this checkout is at {head()[:12]}" in done.output
        )
        assert "To move it to this commit, run `uv run relay-cloud update`." in done.output
        assert moto.client("ec2").describe_instances()["Reservations"] == machines["Reservations"]
        param = moto.client("ssm").get_parameter(Name="/relay/host/release")["Parameter"]
        assert param["Value"] == head()
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=kept)


def test_a_key_is_replaced_only_when_asked_and_the_old_one_is_never_read(
    installed: Installed,
) -> None:
    moto = installed.moto
    env = {**installed.sandbox.env, "SOME_OTHER_NAME": NEW_KEY}
    sandbox = dataclasses.replace(installed.sandbox, env=env)
    flags = [*ARGS, "--provider-key-env", "SOME_OTHER_NAME"]
    kept = run_with_yes(sandbox, flags)
    assert kept.code == 0, kept.output[-3000:]
    assert key_parameter(moto)["value"] == PROVIDER_KEY
    terminal = Terminal(sandbox, [*flags, "--replace-provider-key"])
    terminal.wait_for("Type yes to go ahead")
    assert "Provider key: after you type yes I replace the one at" in terminal.output
    assert key_parameter(moto)["value"] == PROVIDER_KEY
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert key_parameter(moto) == {"type": "SecureString", "value": NEW_KEY, "version": 2}
    assert NEW_KEY not in done.output
    assert PROVIDER_KEY not in done.output
    put_back = [*ARGS, "--replace-provider-key"]
    assert run_with_yes(installed.sandbox, put_back).code == 0
    assert key_parameter(moto)["value"] == PROVIDER_KEY


@pytest.fixture
def fresh(world: tuple[Moto, Sandbox]) -> tuple[Moto, Sandbox]:
    return world


def test_a_commit_that_is_not_on_main_stops_before_the_screen(
    fresh: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = fresh
    github = shared_github()
    github.default = "ahead"
    try:
        done = run_with_yes(sandbox, ARGS)
    finally:
        github.default = "identical"
    assert done.code == 1, done.output[-3000:]
    assert "which is not on sean-reid/relay main" in done.output
    assert "Type yes" not in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_quota_with_no_room_stops_before_the_screen(fresh: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = fresh
    moto.set_quota(default=1)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "needs 2" in done.output
    assert "Service Quotas" in done.output
    assert "Type yes" not in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_cut_after_the_key_is_stored_is_carried_on_without_asking_again(
    fresh: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = fresh
    cut = run_with_yes(sandbox, ARGS, stop_after="secrets")
    assert cut.code == 3, cut.output[-3000:]
    assert key_parameter(moto)["version"] == 1
    assert moto.client("lambda").list_functions()["Functions"] == []
    resumed = run_with_yes(without_key(sandbox), ARGS)
    assert resumed.code == 0, resumed.output[-3000:]
    assert "Model provider API key" not in resumed.output
    assert "Provider key: the one already at" in resumed.output
    assert key_parameter(moto)["version"] == 1


def test_no_child_process_of_a_real_run_sees_the_variable_that_holds_the_key(
    fresh: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    _, sandbox = fresh
    shims, record = tmp_path / "shims", tmp_path / "environments"
    shims.mkdir()
    record.mkdir()
    for name in ("git", "tofu", "node", "npm", "uv", "zip"):
        real = shutil.which(name)
        assert real
        shim = shims / name
        shim.write_text(f'#!/bin/bash\nenv >"{record}/{name}.$$"\nexec "{real}" "$@"\n')
        shim.chmod(0o755)
    env = {**sandbox.env, "PATH": f"{shims}:{sandbox.env['PATH']}"}
    assert env["RELAY_TEST_PROVIDER_KEY"] == PROVIDER_KEY
    done = run_with_yes(dataclasses.replace(sandbox, env=env), ARGS)
    assert done.code == 0, done.output[-3000:]
    seen = sorted(record.iterdir())
    assert {path.name.split(".")[0] for path in seen} >= {"git", "tofu"}
    assert len(seen) > 10
    for path in seen:
        text = path.read_text()
        assert "RELAY_TEST_PROVIDER_KEY=" not in text, path.name
        assert PROVIDER_KEY not in text, path.name

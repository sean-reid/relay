"""An install made by `up` from the files before infra/relay, then `up` from this checkout with
nothing else to change: the state moves under module.relay and AWS is left as it was."""

import dataclasses
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from plan_base import base_commit, unpack

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    objects,
    require_programs,
    run_with_yes,
    run_without_terminal,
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
STATE_KEY = "platform/terraform.tfstate"
NOTICE = "Updating the addresses in the state. Nothing in AWS changes."
SCREEN = "Addresses: "
WRITTEN = {STATE_KEY, f"{STATE_KEY}.tflock"}


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    ids: dict[str, Any]
    objects: dict[str, list[tuple[str, str]]]
    state: str


def inventory(moto: Moto) -> dict[str, Any]:
    """What the install made, by name and id."""
    lam = moto.client("lambda")
    return {
        "buckets": sorted(b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]),
        "functions": {
            f["FunctionName"]: (f["FunctionArn"], f["CodeSha256"])
            for f in lam.list_functions()["Functions"]
        },
        "pools": [
            p["Id"] for p in moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
        ],
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
        "distributions": sorted(
            d["Id"]
            for d in moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]
        ),
        "topics": sorted(t["TopicArn"] for t in moto.client("sns").list_topics()["Topics"]),
        "instances": sorted(
            i["InstanceId"]
            for r in moto.client("ec2").describe_instances()["Reservations"]
            for i in r["Instances"]
        ),
        "volumes": sorted(v["VolumeId"] for v in moto.client("ec2").describe_volumes()["Volumes"]),
        "roles": sorted(r["RoleName"] for r in moto.client("iam").list_roles()["Roles"]),
        "parameters": sorted(
            p["Name"] for p in moto.client("ssm").describe_parameters()["Parameters"]
        ),
    }


def modules(moto: Moto) -> set[str | None]:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    return {r.get("module") for r in json.loads(body)["resources"] if r["mode"] == "managed"}


@pytest.fixture(scope="module")
def installed(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("moves") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    released = unpack(find(), tmp_path_factory.mktemp("before"), base_commit(find()))
    old = run_with_yes(sandbox, ARGS, released=released)
    assert old.code == 0, old.output[-4000:]
    assert modules(stand_in_server) == {None}
    state = stand_in_server.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)
    return Installed(
        stand_in_server,
        sandbox,
        inventory(stand_in_server),
        objects(stand_in_server),
        state["Body"].read().decode(),
    )


def restore(installed: Installed) -> None:
    """The state as the earlier layout left it, with no lock, so a run moves it again."""
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=STATE_KEY, Body=installed.state.encode())
    s3.delete_object(Bucket=STATE_BUCKET, Key=f"{STATE_KEY}.tflock")
    assert modules(installed.moto) == {None}


def only_state_written(installed: Installed) -> None:
    after = objects(installed.moto)
    assert set(after) == set(installed.objects)
    for name, before in installed.objects.items():
        assert set(before) <= set(after[name]), name
        new = {key for key, _ in set(after[name]) - set(before)}
        assert new <= (WRITTEN if name == STATE_BUCKET else set()), (name, new)
    assert inventory(installed.moto) == installed.ids


def test_a_forced_stop_in_the_middle_of_the_move_leaves_the_state_and_aws_as_they_were(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.hold("s3:PutState")
    terminal = Terminal(installed.sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert SCREEN in terminal.output
    assert NOTICE not in terminal.output
    terminal.send("yes")
    terminal.wait_for(NOTICE)
    moto.wait_held("s3:PutState")
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    terminal.send("\x03")
    terminal.wait_for("Stopping OpenTofu now")
    terminal.send("\x03")
    cut = terminal.finish()
    moto.release("s3:PutState", abandon=True)
    assert cut.code == 130, cut.output[-3000:]
    assert modules(moto) == {None}
    only_state_written(installed)

    blocked = run_with_yes(installed.sandbox, ARGS)
    assert blocked.code == 1, blocked.output[-3000:]
    unlock = next(line.strip() for line in blocked.output.splitlines() if "force-unlock" in line)
    done = subprocess.run(
        unlock,
        shell=True,
        input="yes\n",
        env={**installed.sandbox.env, **StandIn(moto.endpoint).tofu_env()},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_run_after_that_says_what_it_does_then_moves_the_state_and_changes_nothing_else(
    installed: Installed,
) -> None:
    moto = installed.moto
    done = run_with_yes(installed.sandbox, ARGS)
    assert done.code == 1, done.output[-4000:]
    assert done.output.index(SCREEN) < done.output.index("Type yes to go ahead")
    assert done.output.index("Type yes to go ahead") < done.output.index(NOTICE)
    assert done.output.index(NOTICE) < done.output.index("The state is up to date.")
    assert "Run `uv run relay-cloud update` to bring every part to it." in done.output
    assert modules(moto) == {"module.relay"}
    only_state_written(installed)


def test_one_ctrl_c_lets_the_move_finish_and_the_run_after_it_finds_none_left(
    installed: Installed,
) -> None:
    moto = installed.moto
    restore(installed)
    moto.hold("s3:PutState")
    terminal = Terminal(installed.sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for(NOTICE)
    moto.wait_held("s3:PutState")
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    moto.release("s3:PutState")
    cut = terminal.finish()
    assert cut.code == 130, cut.output[-3000:]
    assert modules(moto) == {"module.relay"}
    only_state_written(installed)

    again = run_with_yes(installed.sandbox, ARGS)
    assert again.code == 1, again.output[-3000:]
    assert NOTICE not in again.output
    assert "Run `uv run relay-cloud update` to bring every part to it." in again.output
    only_state_written(installed)


def test_a_move_with_another_change_is_shown_and_asked_before_the_state_is_touched(
    installed: Installed,
) -> None:
    moto = installed.moto
    restore(installed)
    changed = [*ARGS[:-1], "9"]
    terminal = Terminal(installed.sandbox, changed)
    terminal.wait_for("Type yes to go ahead")
    assert NOTICE not in terminal.output
    assert "Updating the addresses" not in terminal.output
    assert SCREEN in terminal.output
    assert "Platform: " in terminal.output
    assert modules(moto) == {None}
    terminal.send("no")
    declined = terminal.finish()
    assert declined.code == 1, declined.output[-2000:]
    assert modules(moto) == {None}
    only_state_written(installed)

    done = run_with_yes(installed.sandbox, changed)
    assert done.code == 0, done.output[-3000:]
    assert NOTICE not in done.output
    assert modules(moto) == {"module.relay"}


def test_module_refuses_the_account_of_an_install_up_made(installed: Installed) -> None:
    before = objects(installed.moto)
    done = run_without_terminal(installed.sandbox, ARGS, command="module")
    assert done.code == 1, done.output
    assert "belongs to an install `up` set up" in " ".join(done.output.split())
    assert objects(installed.moto) == before


def test_an_install_from_before_the_owner_object_is_up_s_for_both_commands(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    s3.delete_object(Bucket=STATE_BUCKET, Key="settings/owner.json")
    refused = run_without_terminal(installed.sandbox, ARGS, command="module")
    assert refused.code == 1
    assert "belongs to an install `up` set up" in " ".join(refused.output.split())
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "settings/owner.json" not in keys
    again = run_with_yes(installed.sandbox, ARGS)
    assert again.code == 0, again.output[-2000:]


def test_update_moves_the_addresses_of_an_install_made_before_the_module_and_asks_nothing_for_it(
    installed: Installed,
) -> None:
    restore(installed)
    ec2 = installed.moto.client("ec2")
    machine = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=machine)
    args = ["--profile", "stand-in", "--region", REGION]
    done = run_with_yes(installed.sandbox, args, command="update")
    assert done.code == 0, done.output[-3000:]
    assert done.output.index(SCREEN) < done.output.index(NOTICE)
    assert modules(installed.moto) == {"module.relay"}
    again = run_with_yes(installed.sandbox, args, command="update")
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output
    assert SCREEN not in again.output


def test_update_asks_before_it_moves_the_addresses_and_a_no_changes_nothing(
    installed: Installed,
) -> None:
    restore(installed)
    args = ["--profile", "stand-in", "--region", REGION]
    refused = run_with_yes(installed.sandbox, args, command="update", answer="no")
    assert refused.code == 1, refused.output[-3000:]
    assert SCREEN in refused.output
    assert NOTICE not in refused.output
    assert modules(installed.moto) == {None}


def test_outputs_for_an_install_that_up_looks_after_are_refused_without_a_question_or_a_write(
    installed: Installed, tmp_path: Path
) -> None:
    file = tmp_path / "outputs.json"
    file.write_text("{}")
    mark = len(installed.moto.writes())
    done = run_without_terminal(
        installed.sandbox,
        ["--profile", "stand-in", "--region", REGION, "--outputs", str(file)],
        command="update",
    )
    assert done.code == 1, done.output[-2000:]
    text = " ".join(done.output.split())
    assert (
        "`up` looks after this install's infrastructure itself, so --outputs does not apply" in text
    )
    assert "Type yes" not in done.output
    assert installed.moto.writes()[mark:] == []


@pytest.mark.parametrize("command", ["up", "update"])
def test_a_move_that_is_all_there_is_is_refused_without_a_terminal_and_the_state_stays(
    installed: Installed, command: str
) -> None:
    restore(installed)
    args = ARGS if command == "up" else ["--profile", "stand-in", "--region", REGION]
    mark = len(installed.moto.writes())
    done = run_without_terminal(installed.sandbox, args, command=command)
    assert done.code == 1, done.output[-2000:]
    assert "no terminal to type yes in" in " ".join(done.output.split())
    assert NOTICE not in done.output
    assert modules(installed.moto) == {None}
    assert installed.moto.writes()[mark:] == []


DOWN = ["--profile", "stand-in", "--region", REGION]
WRONG = ["--confirm-account", "000000000000"]


def resources_in_state(moto: Moto) -> int:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    return sum(len(r["instances"]) for r in json.loads(body)["resources"] if r["mode"] == "managed")


def test_down_checks_an_install_with_old_addresses_before_and_after_the_move(
    installed: Installed,
) -> None:
    ec2 = installed.moto.client("ec2")
    ids = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=ids)
    for moved in (False, True):
        restore(installed)
        if moved:
            done = run_with_yes(installed.sandbox, ARGS)
            assert done.code in (0, 1), done.output[-2000:]
            assert modules(installed.moto) == {"module.relay"}
        refused = run_without_terminal(installed.sandbox, [*DOWN, *WRONG], command="down")
        assert refused.code == 1, refused.output[-3000:]
        assert f"Remove relay from AWS account {ACCOUNT}" in refused.output
        assert "That wasn't the account number, so I changed nothing." in refused.output
        assert modules(installed.moto) == ({"module.relay"} if moved else {None})


def test_down_removes_an_install_with_old_addresses_while_the_move_is_pending(
    installed: Installed,
) -> None:
    restore(installed)
    ec2 = installed.moto.client("ec2")
    ids = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=ids)
    count = resources_in_state(installed.moto)
    done = run_without_terminal(
        installed.sandbox, [*DOWN, "--confirm-account", ACCOUNT], command="down"
    )
    assert done.code == 0, done.output[-3000:]
    assert f"Removing {count} resources" in done.output
    assert installed.moto.client("dynamodb").list_tables()["TableNames"] == []
    assert installed.moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"] == []

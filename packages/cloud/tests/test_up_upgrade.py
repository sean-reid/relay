"""An account installed by the command as the base branch has it, with the worker off, then
`up` from this checkout.

The earlier install is made by the earlier code itself, unpacked from the base branch and run
beside this one, so nothing about its shape is assumed."""

import dataclasses
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket, build
from relay_cloud.checkout import find
from stand_in_world import ACCOUNT, Moto, Released, Terminal, require_programs, run_with_yes

pytestmark = pytest.mark.tofu

BASE = os.environ.get("RELAY_PLAN_BASE", "abba392d46eb863c4588657a5e827b3b53d823ca")
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
OLD_ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "7",
]
NEW_ARGS = ["--profile", "stand-in", "--region", REGION]


@dataclasses.dataclass
class Upgrade:
    moto: Moto
    sandbox: Sandbox
    before: dict[str, Any]


def unpack_base(root: Path, destination: Path) -> Released:
    try:
        archive = subprocess.run(
            ["git", "-C", str(root), "archive", BASE],
            capture_output=True,
            check=True,
            timeout=120,
        ).stdout
    except subprocess.CalledProcessError:
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(f"{BASE} is not in this checkout, so there is no earlier version to run")
        pytest.skip(f"{BASE} is not in this checkout")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")
    subprocess.run(["git", "init", "-q"], cwd=destination, check=True)
    subprocess.run(["git", "add", "-A"], cwd=destination, check=True)
    (destination / "dist").mkdir()
    shutil.copy2(
        build.package_api(root, os.environ, reuse=True), destination / "dist" / "relay-api.zip"
    )
    (destination / "dashboard" / "dist").symlink_to(
        build.build_dashboard(root, os.environ, reuse=True)
    )
    main = destination / "packages" / "cloud" / "tests" / "support" / "stand_in_main.py"
    return Released(main, {"PYTHONPATH": str(destination / "packages" / "cloud" / "src")})


def inventory(moto: Moto) -> dict[str, Any]:
    """What an install made, by what each thing is called and its id."""
    s3, lam, idp = moto.client("s3"), moto.client("lambda"), moto.client("cognito-idp")
    pool = idp.list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    return {
        "buckets": sorted(b["Name"] for b in s3.list_buckets()["Buckets"]),
        "functions": {
            f["FunctionName"]: f["CodeSha256"] for f in lam.list_functions()["Functions"]
        },
        "pool": pool,
        "table": moto.client("dynamodb").describe_table(TableName="relay-main")["Table"][
            "TableArn"
        ],
        "distributions": sorted(
            d["Id"]
            for d in moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]
        ),
        "topics": sorted(t["TopicArn"] for t in moto.client("sns").list_topics()["Topics"]),
    }


@pytest.fixture(scope="module")
def upgrade(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Upgrade:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("upgrade") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    released = unpack_base(find(), tmp_path_factory.mktemp("base"))
    old = run_with_yes(sandbox, OLD_ARGS, released=released)
    assert old.code == 0, old.output[-4000:]
    return Upgrade(stand_in_server, sandbox, inventory(stand_in_server))


def test_the_earlier_install_has_no_worker_and_its_own_settings(upgrade: Upgrade) -> None:
    s3 = upgrade.moto.client("s3")
    settings = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    )
    assert settings["worker_enabled"] is False
    assert "worker_release" not in settings
    assert upgrade.moto.client("ec2").describe_instances()["Reservations"] == []
    assert "relay-lifecycle" not in upgrade.before["functions"]


def test_up_shows_what_it_adds_and_deletes_nothing_then_keeps_the_stored_answers(
    upgrade: Upgrade,
) -> None:
    moto, sandbox = upgrade.moto, upgrade.sandbox
    moto.beats = False
    terminal = Terminal(sandbox, NEW_ARGS)
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output
    assert "Emails to owner@example.com: an SNS subscription to confirm." in screen
    assert "Limit on model spend: $7 a month" in screen
    assert "0 to delete" in screen
    assert "Worker machine: a t4g.large" in screen
    assert "aws_lambda_function.api (environment)" in screen
    assert "publish its function again and move the live alias" in screen
    assert "to update in place" in screen
    assert "Dashboard: upload" not in screen
    assert "Login: create" not in screen
    assert moto.client("ec2").describe_instances()["Reservations"] == []
    terminal.send("yes")
    terminal.wait_for("Waiting for the worker's first beat")
    moto.beats = True
    done = terminal.finish()
    assert done.code == 0, done.output[-4000:]
    assert "Putting the API's new settings live." in done.output
    assert "Worker: the first beat came at" in done.output
    after = inventory(moto)
    for name in ("pool", "table", "distributions"):
        assert after[name] == upgrade.before[name]
    assert set(upgrade.before["buckets"]) <= set(after["buckets"])
    assert set(upgrade.before["topics"]) <= set(after["topics"])
    for name, sha in upgrade.before["functions"].items():
        assert after["functions"][name] == sha, name
    assert {"relay-lifecycle", "relay-notify", "relay-github-token"} <= set(after["functions"])
    live = moto.client("lambda").get_function_configuration(
        FunctionName="relay-api", Qualifier="live"
    )
    assert live["Environment"]["Variables"]["RELAY_LIFECYCLE_FUNCTION"] == "relay-lifecycle"
    assert live["Environment"]["Variables"]["RELAY_MONTH_LIMIT_USD"] == "7"
    settings = json.loads(
        moto.client("s3")
        .get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"]
        .read()
    )
    assert (settings["owner_email"], settings["month_limit_usd"]) == ("owner@example.com", "7")
    assert settings["worker_enabled"] is True


def test_a_second_run_after_the_upgrade_has_nothing_left_to_do(upgrade: Upgrade) -> None:
    done = run_with_yes(upgrade.sandbox, NEW_ARGS)
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output

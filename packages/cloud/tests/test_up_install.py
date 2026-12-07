"""The real command and real tofu, against a moto server on loopback."""

import json
import stat
import zipfile
from pathlib import Path

import pytest

from aws_sandbox import Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, emails, objects, run_with_yes

pytestmark = pytest.mark.tofu

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    "us-west-2",
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
STATE_BUCKET = bucket.name_for(ACCOUNT, "us-west-2", "relay")


def cloud_dir(sandbox: Sandbox) -> Path:
    return sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-us-west-2-relay"


def test_a_fresh_install_then_a_repeat_that_changes_nothing(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    first = run_with_yes(sandbox, ARGS)
    assert first.code == 0, first.output[-4000:]
    s3 = moto.client("s3")
    assert s3.get_bucket_versioning(Bucket=STATE_BUCKET)["Status"] == "Enabled"
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "platform/terraform.tfstate" in keys
    assert "settings/platform.json" in keys
    assert any(key.startswith("artifacts/relay-api-") for key in keys)
    settings = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    )
    assert settings["owner_email"] == "owner@example.com"
    assert settings["worker_enabled"] is False
    assert "index.html" in [
        o["Key"] for o in s3.list_objects_v2(Bucket="relay-dashboard-" + _suffix(moto))["Contents"]
    ]
    pools = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
    users = moto.client("cognito-idp").list_users(UserPoolId=pools[0]["Id"])["Users"]
    assert emails(users) == ["owner@example.com"]
    assert (sandbox.home / ".relay" / "env").read_text().startswith("RELAY_API_URL=")
    assert moto.client("lambda").get_function(FunctionName="relay-api")

    package = Path(__file__).resolve().parents[3] / "dist" / "relay-api.zip"
    with zipfile.ZipFile(package) as archive:
        unreadable = [i.filename for i in archive.infolist() if not (i.external_attr >> 16) & 0o004]
    assert unreadable == []

    before = objects(moto)
    second = run_with_yes(sandbox, ARGS)
    assert second.code == 0, second.output[-4000:]
    assert "Nothing to change" in second.output, second.output
    assert "Type yes" not in second.output
    assert objects(moto) == before


def test_files_under_the_cloud_directory_are_private(world: tuple[Moto, Sandbox]) -> None:
    _, sandbox = world
    assert run_with_yes(sandbox, ARGS).code == 0
    root = cloud_dir(sandbox)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    seen = 0
    for path in root.rglob("*"):
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            assert mode == 0o700, path
        elif not mode & stat.S_IXUSR:
            assert mode == 0o600, path
            seen += 1
    assert seen > 5
    assert stat.S_IMODE((sandbox.home / ".relay" / "env").stat().st_mode) == 0o600


def _suffix(moto: Moto) -> str:
    names: list[str] = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    return dashboard.removeprefix("relay-dashboard-")

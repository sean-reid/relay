"""infra/platform is also applied by hand. With the variable values such an install already has,
the files in this checkout must plan no difference against what the base branch's files made."""

import io
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import plans, tofu
from relay_cloud.aws import Connection
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, require_programs

pytestmark = pytest.mark.tofu

BASE = os.environ.get("RELAY_PLAN_BASE", "abba392d46eb863c4588657a5e827b3b53d823ca")
RELEASE = "0123456789abcdef0123456789abcdef01234567"


def base_files(root: Path, destination: Path) -> None:
    try:
        archive = subprocess.run(
            ["git", "-C", str(root), "archive", BASE, "infra/platform"],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except subprocess.CalledProcessError:
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(f"{BASE} is not in this checkout, so there is nothing to compare with")
        pytest.skip(f"{BASE} is not in this checkout")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")


def prepared(source: Path, destination: Path, stand_in: StandIn) -> Path:
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(".terraform*", "*.tfstate*"))
    override = tofu.provider_override(ACCOUNT, stand_in, tofu._aliases(destination))
    (destination / tofu.PROVIDER_OVERRIDE).write_text(override)
    tofu.local_backend(destination)
    return destination


def runner(directory: Path, data: Path, sandbox: Sandbox, stand_in: StandIn) -> tofu.Tofu:
    env = Connection("stand-in", REGION, stand_in).tofu_env(sandbox.env)
    return tofu.Tofu(directory, data, env, say=lambda line: None)


def variables(tmp_path: Path, enabled: bool) -> Path:
    package = tmp_path / "package.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("handler.py", "")
    values: dict[str, Any] = {
        "region": REGION,
        "owner_email": "owner@example.com",
        "controller_principal_arn": f"arn:aws:iam::{ACCOUNT}:user/owner",
        "api_artifact": {"filename": str(package)},
        "worker_enabled": enabled,
    }
    if enabled:
        values["worker_release"] = RELEASE
    path = tmp_path / "vars.tfvars.json"
    path.write_text(json.dumps(values))
    return path


@pytest.mark.parametrize("enabled", [False, True], ids=["worker off", "worker on"])
def test_this_checkouts_files_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox], tmp_path: Path, enabled: bool
) -> None:
    require_programs()
    moto, sandbox = world
    stand_in = StandIn(moto.endpoint)
    root = find()
    old_files, new_files = tmp_path / "old-source", tmp_path / "new-source"
    base_files(root, old_files)
    shutil.copytree(root / "infra" / "platform", new_files / "infra" / "platform")
    var_file = variables(tmp_path, enabled)

    old = prepared(old_files / "infra" / "platform", tmp_path / "old", stand_in)
    first = runner(old, tmp_path / "old-data", sandbox, stand_in)
    first.init()
    out = tmp_path / "old.tfplan"
    first.plan(var_file, out, lock=True, what="planning the base files")
    first.apply(out, what="applying the base files")
    again = first.plan(var_file, out, lock=True, what="planning the base files")
    assert plans.summarize(again).empty, plans.summarize(again).changed

    new = prepared(new_files / "infra" / "platform", tmp_path / "new", stand_in)
    shutil.copy2(old / "terraform.tfstate", new / "terraform.tfstate")
    second = runner(new, tmp_path / "new-data", sandbox, stand_in)
    second.init()
    shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning this checkout")
    assert plans.summarize(shown).empty
    if enabled:
        other = json.loads(var_file.read_text())
        other["broker_artifact"] = {
            "s3_bucket": "somewhere-else",
            "s3_key": "artifacts/relay-broker-other.zip",
            "s3_object_version": "v2",
        }
        var_file.write_text(json.dumps(other))
        shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning again")
        assert plans.summarize(shown).empty
        broker_file = new / "worker_broker.tf"
        text = broker_file.read_text()
        function = text.index('resource "aws_lambda_function" "broker"')
        ignored = text.index("    ignore_changes", function)
        line_end = text.index("\n", ignored)
        broker_file.write_text(text[:ignored] + "    ignore_changes = []" + text[line_end:])
        shown = second.plan(
            var_file, tmp_path / "mutated.tfplan", lock=True, what="planning once more"
        )
        assert plans.summarize(shown).changes == {"aws_lambda_function.broker[0]": ("update",)}

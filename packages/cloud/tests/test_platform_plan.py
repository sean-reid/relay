"""infra/platform is also applied by hand. With the variable values such an install already has,
the files in this checkout must plan no difference against what the base branch's files made."""

import io
import json
import os
import re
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

BASE = os.environ.get("RELAY_PLAN_BASE", "30dc8e5ad739d5b4b9f5cd6185af3bc643674c08")
RELEASE = "0123456789abcdef0123456789abcdef01234567"
RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)"', re.MULTILINE)
MOVED = re.compile(r"^moved \{\s*from\s*=\s*(\S+)\s*to\s*=\s*(\S+)\s*\}", re.MULTILINE)
IGNORED = shutil.ignore_patterns(".terraform*", "*.tfstate*")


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


def pinned(directory: Path, stand_in: StandIn) -> Path:
    override = tofu.provider_override(ACCOUNT, stand_in, tofu._aliases(directory))
    (directory / tofu.PROVIDER_OVERRIDE).write_text(override)
    tofu.local_backend(directory)
    return directory


def lay_out(root: Path, destination: Path, stand_in: StandIn) -> Path:
    """infra/platform and the module it calls, side by side as `relay-cloud up` lays them."""
    for name in ("platform", "relay"):
        shutil.copytree(root / "infra" / name, destination / name, ignore=IGNORED)
    return pinned(destination / "platform", stand_in)


def runner(directory: Path, data: Path, sandbox: Sandbox, stand_in: StandIn) -> tofu.Tofu:
    env = Connection("stand-in", REGION, stand_in).tofu_env(sandbox.env)
    return tofu.Tofu(directory, data, env, say=lambda line: None)


def variables(tmp_path: Path, enabled: bool, extra: dict[str, Any] | None = None) -> Path:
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
    path.write_text(json.dumps({**values, **(extra or {})}))
    return path


def state_addresses(state: Path) -> set[str]:
    """Every managed resource instance the state holds, as an address."""
    found = set()
    for resource in json.loads(state.read_text())["resources"]:
        if resource["mode"] != "managed":
            continue
        for instance in resource["instances"]:
            key = instance.get("index_key")
            suffix = "" if key is None else f"[{json.dumps(key)}]"
            found.add(f"{resource['type']}.{resource['name']}{suffix}")
    return found


def kinds(shown: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """What the plan does to each managed resource, including the ones it only moves."""
    return {
        item["address"]: tuple(item["change"]["actions"])
        for item in shown["resource_changes"]
        if item.get("mode", "managed") == "managed"
    }


def moves(shown: dict[str, Any]) -> dict[str, str]:
    return {
        item["previous_address"]: item["address"]
        for item in shown["resource_changes"]
        if item.get("previous_address")
    }


def without_move(platform: Path, address: str) -> None:
    moved = platform / "moved.tf"
    text = moved.read_text()
    block = re.search(rf"moved \{{\n  from = {re.escape(address)}\n.*?\n\}}\n\n?", text, re.S)
    assert block, address
    moved.write_text(text[: block.start()] + text[block.end() :])


@pytest.mark.parametrize("enabled", [False, True], ids=["worker off", "worker on"])
def test_this_checkouts_files_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox], tmp_path: Path, enabled: bool
) -> None:
    require_programs()
    moto, sandbox = world
    stand_in = StandIn(moto.endpoint)
    root = find()
    old_files = tmp_path / "old-source"
    base_files(root, old_files)
    var_file = variables(tmp_path, enabled)

    old = old_files / "infra" / "platform"
    shutil.copytree(old, tmp_path / "old", ignore=IGNORED)
    old = pinned(tmp_path / "old", stand_in)
    first = runner(old, tmp_path / "old-data", sandbox, stand_in)
    first.init()
    out = tmp_path / "old.tfplan"
    first.plan(var_file, out, lock=True, what="planning the base files")
    first.apply(out, what="applying the base files")
    again = first.plan(var_file, out, lock=True, what="planning the base files")
    assert plans.summarize(again).empty, plans.summarize(again).changed

    new = lay_out(root, tmp_path / "new", stand_in)
    shutil.copy2(old / "terraform.tfstate", new / "terraform.tfstate")
    second = runner(new, tmp_path / "new-data", sandbox, stand_in)
    second.init()
    shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning this checkout")
    assert plans.summarize(shown).empty
    held = state_addresses(new / "terraform.tfstate")
    assert len(held) > (60 if enabled else 25)
    assert set(kinds(shown).values()) == {("no-op",)}
    assert moves(shown) == {address: f"module.relay.{address}" for address in held}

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
        broker_file = tmp_path / "new" / "relay" / "worker_broker.tf"
        text = broker_file.read_text()
        function = text.index('resource "aws_lambda_function" "broker"')
        ignored = text.index("    ignore_changes", function)
        line_end = text.index("\n", ignored)
        broker_file.write_text(text[:ignored] + "    ignore_changes = []" + text[line_end:])
        shown = second.plan(
            var_file, tmp_path / "mutated.tfplan", lock=True, what="planning once more"
        )
        assert plans.summarize(shown).changes == {"aws_lambda_function.broker[0]": ("update",)}
        broker_file.write_text(text)

        without_move(new, "aws_sns_topic.owner")
        shown = second.plan(var_file, tmp_path / "lost.tfplan", lock=True, what="planning a loss")
        lost = plans.summarize(shown)
        assert not lost.empty
        assert lost.changes["aws_sns_topic.owner"] == ("delete",)
        assert lost.changes["module.relay.aws_sns_topic.owner"] == ("create",)


def old_resources(root: Path, destination: Path) -> set[tuple[str, str]]:
    base_files(root, destination)
    found: set[tuple[str, str]] = set()
    for path in (destination / "infra" / "platform").glob("*.tf"):
        found |= set(RESOURCE.findall(path.read_text()))
    return found


def test_every_resource_of_the_base_layout_has_a_move_into_the_module(tmp_path: Path) -> None:
    root = find()
    old = old_resources(root, tmp_path)
    assert len(old) > 100
    declared = set(MOVED.findall((root / "infra" / "platform" / "moved.tf").read_text()))
    missing = sorted(
        f"{kind}.{name}"
        for kind, name in old
        if (f"{kind}.{name}", f"module.relay.{kind}.{name}") not in declared
    )
    assert missing == []
    inside: set[str] = set()
    for path in (root / "infra" / "relay").glob("*.tf"):
        inside |= {
            f"module.relay.{kind}.{name}" for kind, name in RESOURCE.findall(path.read_text())
        }
    assert sorted(to for _, to in declared if to not in inside) == []


def test_the_module_holds_no_provider_configuration_and_no_backend() -> None:
    for path in (find() / "infra" / "relay").glob("*.tf"):
        text = path.read_text()
        assert not re.search(r'^provider\s+"', text, re.MULTILINE), path.name
        assert not re.search(r'^\s*backend\s+"', text, re.MULTILINE), path.name


def test_the_root_declares_every_module_variable_with_the_module_default() -> None:
    def declared(directory: str) -> dict[str, str | None]:
        text = (find() / "infra" / directory / "variables.tf").read_text()
        found: dict[str, str | None] = {}
        for name, body in re.findall(r'^variable "(\w+)" \{\n(.*?)\n\}\n', text, re.S | re.M):
            default = re.search(r"^  default\s*=\s*(.+)$", body, re.MULTILINE)
            found[name] = default.group(1) if default else None
        return found

    module, root = declared("relay"), declared("platform")
    assert set(root) - {"region"} <= set(module)
    for name, default in root.items():
        if name != "region":
            assert module[name] == default, name
    called = (find() / "infra" / "platform" / "main.tf").read_text()
    assert sorted(set(root) - {"region"}) == sorted(
        re.findall(r"^  (\w+) += var\.\1$", called, re.M)
    )

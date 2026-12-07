"""infra/platform is also applied by hand. With the variable values such an install already has,
the files in this checkout must plan no difference against what the files before the move to
infra/relay made."""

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

RELEASE = "0123456789abcdef0123456789abcdef01234567"
RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)"', re.MULTILINE)
MOVED = re.compile(r"^moved \{\s*from\s*=\s*(\S+)\s*to\s*=\s*(\S+)\s*\}", re.MULTILINE)
IGNORED = shutil.ignore_patterns(".terraform*", "*.tfstate*")
LIFECYCLE = "aws_s3_bucket_lifecycle_configuration"
OPTIONS = {
    "dashboard_domain": "relay.example.com",
    "ci_deploy_repository": "owner/name",
    "ci_deploy_repository_id": "123456",
    "ci_deploy_subject_prefix": "repo:owner@1/name@2",
    "routing_repositories": ["owner/name"],
    "broker_repositories": ["owner/name"],
    "budget_usd": 50,
    "month_limit_usd": "250.00",
    "lifecycle_schedule_enabled": True,
}


def base_commit(root: Path) -> str:
    """The commit before the one that gave infra/relay its versions.tf, from the history this
    checkout has, so it stays the same commit after a squash merge. It fails when there is none,
    or when the history is too short to hold its parent, instead of comparing with nothing."""
    given = os.environ.get("RELAY_PLAN_BASE")
    if given:
        return given
    added = subprocess.run(
        [
            *("git", "-C", str(root), "log", "--first-parent", "--no-renames"),
            *("--diff-filter=A", "--format=%H", "HEAD", "--", "infra/relay/versions.tf"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    ).stdout.split()
    if not added:
        pytest.fail("no commit in this checkout's history added infra/relay, so I have no base")
    parent = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{added[-1]}^"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if parent.returncode:
        pytest.fail(f"{added[-1]} has no parent here: fetch the full history (fetch-depth: 0)")
    return parent.stdout.strip()


def base_files(root: Path, destination: Path) -> None:
    base = base_commit(root)
    try:
        archive = subprocess.run(
            ["git", "-C", str(root), "archive", base, "infra/platform"],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except subprocess.CalledProcessError:
        pytest.fail(f"{base} is not in this checkout, so there is nothing to compare with")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")
    if not (destination / "infra" / "platform" / "api.tf").is_file():
        pytest.fail(f"{base} does not hold the resources in infra/platform, so it is not a base")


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


def with_old_lifecycle_names(state: Path) -> None:
    """The state as it was when both lifecycle rules were one resource with two keys."""
    document = json.loads(state.read_text())
    kept: list[dict[str, Any]] = []
    joined: dict[str, Any] | None = None
    for resource in document["resources"]:
        if resource["type"] == LIFECYCLE and resource["name"] in ("inputs", "reports"):
            for instance in resource["instances"]:
                instance["index_key"] = resource["name"]
            if joined is None:
                joined = {**resource, "name": "inputs_reports", "instances": []}
                kept.append(joined)
            joined["instances"] += resource["instances"]
        else:
            kept.append(resource)
    document["resources"] = kept
    state.write_text(json.dumps(document))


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


CASES = {
    "worker off": (False, {}, False, False),
    "worker on": (True, {}, False, False),
    "every option on": (True, OPTIONS, False, False),
    "the OIDC provider already there": (
        True,
        {**OPTIONS, "ci_oidc_provider_exists": True},
        False,
        True,
    ),
    "the dashboard on its own domain": (
        True,
        {**OPTIONS, "dashboard_domain_live": True},
        False,
        False,
    ),
    "the old lifecycle names": (False, {}, True, False),
}


@pytest.mark.parametrize(("enabled", "extra", "old_names", "oidc"), CASES.values(), ids=CASES)
def test_this_checkouts_files_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox],
    tmp_path: Path,
    enabled: bool,
    extra: dict[str, Any],
    old_names: bool,
    oidc: bool,
) -> None:
    require_programs()
    moto, sandbox = world
    stand_in = StandIn(moto.endpoint)
    if oidc:
        moto.client("iam").create_open_id_connect_provider(
            Url="https://token.actions.githubusercontent.com", ClientIDList=["sts.amazonaws.com"]
        )
    root = find()
    old_files = tmp_path / "old-source"
    base_files(root, old_files)
    var_file = variables(tmp_path, enabled, extra)

    shutil.copytree(old_files / "infra" / "platform", tmp_path / "old", ignore=IGNORED)
    old = pinned(tmp_path / "old", stand_in)
    first = runner(old, tmp_path / "old-data", sandbox, stand_in)
    first.init()
    out = tmp_path / "old.tfplan"
    first.plan(var_file, out, lock=True, what="planning the base files")
    first.apply(out, what="applying the base files")
    again = first.plan(var_file, out, lock=True, what="planning the base files")
    before = plans.summarize(again)

    new = lay_out(root, tmp_path / "new", stand_in)
    shutil.copy2(old / "terraform.tfstate", new / "terraform.tfstate")
    if old_names:
        with_old_lifecycle_names(new / "terraform.tfstate")
    second = runner(new, tmp_path / "new-data", sandbox, stand_in)
    second.init()
    shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning this checkout")
    assert plans.summarize(shown).changes == before.changes
    assert plans.summarize(shown).changed == before.changed
    held = state_addresses(new / "terraform.tfstate")
    assert len(held) > (60 if enabled else 25)
    assert set(kinds(shown).values()) == (
        {("no-op",)} if before.empty else {("no-op",), ("update",)}
    )
    renamed = {
        f'{LIFECYCLE}.inputs_reports["{key}"]': f"module.relay.{LIFECYCLE}.{key}"
        for key in ("inputs", "reports")
    }
    expected = {a: renamed.get(a, f"module.relay.{a}") for a in held}
    assert moves(shown) == expected
    assert plans.summarize(shown).moved == len(held)

    if case_is_plain_worker(enabled, extra, old_names):
        other = json.loads(var_file.read_text())
        other["broker_artifact"] = {
            "s3_bucket": "somewhere-else",
            "s3_key": "artifacts/relay-broker-other.zip",
            "s3_object_version": "v2",
        }
        var_file.write_text(json.dumps(other))
        shown = second.plan(var_file, tmp_path / "new.tfplan", lock=True, what="planning again")
        assert plans.summarize(shown).changes == before.changes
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

    if enabled:
        moved_file = new / "moved.tf"
        kept = moved_file.read_text()
        without_move(new, "aws_sns_topic.owner")
        shown = second.plan(var_file, tmp_path / "lost.tfplan", lock=True, what="planning a loss")
        lost = plans.summarize(shown)
        assert not lost.empty
        assert lost.changes["aws_sns_topic.owner"] == ("delete",)
        assert lost.changes["module.relay.aws_sns_topic.owner"] == ("create",)
        moved_file.write_text(kept)

    saved = tmp_path / "moves.tfplan"
    shown = second.plan(var_file, saved, lock=True, what="planning the moves")
    second.apply(saved, what="applying the moves")
    shown = second.plan(var_file, tmp_path / "after.tfplan", lock=True, what="planning after")
    assert plans.summarize(shown).changes == before.changes
    assert plans.summarize(shown).moved == 0
    assert moves(shown) == {}


def case_is_plain_worker(enabled: bool, extra: dict[str, Any], old_names: bool) -> bool:
    return enabled and not extra and not old_names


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


def test_the_root_declares_every_module_variable_and_output_as_the_module_does() -> None:
    def variables(directory: str) -> dict[str, tuple[str | None, str | None]]:
        text = (find() / "infra" / directory / "variables.tf").read_text()
        found: dict[str, tuple[str | None, str | None]] = {}
        for name, body in re.findall(r'^variable "(\w+)" \{\n(.*?)\n\}\n', text, re.S | re.M):
            default = re.search(r"^  default\s*=\s*(.+)$", body, re.MULTILINE)
            described = re.search(r"^  description\s*=\s*(.+)$", body, re.MULTILINE)
            found[name] = (default and default.group(1), described and described.group(1))
        return found

    def outputs(directory: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for path in (find() / "infra" / directory).glob("*.tf"):
            for name, body in re.findall(
                r'^output "(\w+)" \{\n(.*?)\n\}\n', path.read_text(), re.S | re.M
            ):
                described = re.search(r"^  description\s*=\s*(.+)$", body, re.MULTILINE)
                assert described, name
                found[name] = described.group(1)
        return found

    module, root = variables("relay"), variables("platform")
    assert set(root) - {"region"} <= set(module)
    for name, same in root.items():
        if name != "region":
            assert module[name] == same, name
    called = (find() / "infra" / "platform" / "main.tf").read_text()
    wired = re.findall(r"^  (\w+) += var\.\1$", called, re.M)
    assert sorted(set(root) - {"region"}) == sorted(wired)
    assert outputs("platform") == outputs("relay")

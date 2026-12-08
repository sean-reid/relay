"""What the tests of the move into infra/relay share: the base layout's files and the frozen new
one, a runner of OpenTofu on the stand-in, the variable values an install has, and what a plan
says about moves."""

import io
import json
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from plan_base import base_commit, move_commit

from aws_sandbox import REGION, Sandbox
from relay_cloud import plans, tofu
from relay_cloud.aws import Connection
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT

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


# What the stand-in plans again after the base layout's own apply, which the real provider does
# not: it does not return the distribution's certificate settings once the domain is live, so the
# plan keeps proposing them and the policies built from the distribution's address.
STAND_IN_DIFFERENCES = {
    "the dashboard on its own domain": {
        "aws_cloudfront_distribution.dashboard": ["viewer_certificate"],
        "aws_iam_role_policy.ci_deploy[0]": ["policy"],
        "aws_s3_bucket_policy.dashboard": ["policy"],
    }
}


def holds(shown: dict[str, Any], targets: set[str]) -> None:
    """The rule that lasts, for the files as they are now: nothing is deleted or replaced, and no
    address of the base is made anew."""
    for address, actions in kinds(shown).items():
        assert "delete" not in actions, f"{address} would be deleted or replaced"
        if address in targets:
            assert actions in (("no-op",), ("update",)), f"{address} would be made anew"


def exactly(shown: dict[str, Any], before: plans.Plan, case: str) -> None:
    """The move itself: the base layout's own plan after its own apply is what the plan of the
    files as the move left them shows, and nothing is created, updated, deleted or replaced beyond
    it."""
    allowed = STAND_IN_DIFFERENCES.get(case, {})
    assert before.changed == allowed
    assert before.changes == dict.fromkeys(allowed, ("update",))
    summary = plans.summarize(shown)
    assert summary.changes == before.changes
    assert summary.changed == before.changed
    assert set(kinds(shown).values()) == {("no-op",)} | ({("update",)} if allowed else set())


def frozen_files(root: Path, destination: Path, stand_in: StandIn) -> Path:
    """infra/platform and infra/relay as the commit that gave it moved blocks had them."""
    commit = move_commit(root)
    archive = subprocess.run(
        ["git", "-C", str(root), "archive", commit, "infra/platform", "infra/relay"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination / "tree", filter="data")
    for name in ("platform", "relay"):
        shutil.copytree(destination / "tree" / "infra" / name, destination / name, ignore=IGNORED)
    return pinned(destination / "platform", stand_in)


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


def case_is_plain_worker(enabled: bool, extra: dict[str, Any], old_names: bool) -> bool:
    return enabled and not extra and not old_names


def old_resources(root: Path, destination: Path) -> set[tuple[str, str]]:
    base_files(root, destination)
    found: set[tuple[str, str]] = set()
    for path in (destination / "infra" / "platform").glob("*.tf"):
        found |= set(RESOURCE.findall(path.read_text()))
    return found

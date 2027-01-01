"""A stack of its own that calls infra/relay, planned against the stand-in on empty state."""

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import tofu
from relay_cloud.aws import Connection
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT

RELEASE = "0123456789abcdef0123456789abcdef01234567"
IGNORED = shutil.ignore_patterns(".terraform*", "*.tfstate*", "*.tfplan")


def environment(sandbox: Sandbox, stand_in: StandIn, data: Path) -> dict[str, str]:
    return {
        **Connection("stand-in", REGION, stand_in).tofu_env(sandbox.env),
        "TF_DATA_DIR": str(data),
        "TF_IN_AUTOMATION": "1",
        "TF_INPUT": "0",
        "CHECKPOINT_DISABLE": "1",
    }


def execute(
    binary: str, directory: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [binary, *args],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


def require(binary: str) -> None:
    """tofu must be there; terraform is skipped when it is not, unless the run says it must be."""
    if shutil.which(binary) is None:
        if binary == "tofu" or os.environ.get("RELAY_REQUIRE_TERRAFORM") == "1":
            pytest.fail(f"{binary} is not installed")
        pytest.skip(f"{binary} is not installed")


class Caller:
    def __init__(
        self,
        tmp_path: Path,
        sandbox: Sandbox,
        stand_in: StandIn,
        binary: str = "tofu",
        east_region: str = "us-east-1",
    ):
        self.east_region = east_region
        self.binary = binary
        self.directory = tmp_path / "caller"
        self.data = tmp_path / "data"
        self.directory.mkdir()
        shutil.copytree(find().root / "infra" / "relay", tmp_path / "relay", ignore=IGNORED)
        package = tmp_path / "package.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("handler.py", "")
        self.package = str(package)
        override = tofu.provider_override(ACCOUNT, stand_in, ("us_east_1",))
        (self.directory / tofu.PROVIDER_OVERRIDE).write_text(override)
        self.env = environment(sandbox, stand_in, self.data)
        self.write()

    def write(self, **inputs: Any) -> None:
        arguments: dict[str, Any] = {
            "source": "../relay",
            "providers": {"aws": "aws", "aws.us_east_1": "aws.us_east_1"},
            "owner_email": "owner@example.com",
            "controller_principal_arn": f"arn:aws:iam::{ACCOUNT}:user/owner",
            "api_artifact": {"filename": self.package},
            "worker_enabled": True,
            "worker_release": RELEASE,
        }
        arguments.update(inputs)
        stack = {
            "provider": {
                "aws": [{"region": REGION}, {"alias": "us_east_1", "region": self.east_region}]
            },
            "module": {"relay": arguments},
        }
        (self.directory / "main.tf.json").write_text(json.dumps(stack))

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return execute(self.binary, self.directory, self.env, *args)

    def init(self) -> None:
        done = self.run("init", "-input=false", "-no-color")
        assert done.returncode == 0, done.stdout + done.stderr

    def plan(self, **inputs: Any) -> dict[str, Any]:
        """The saved plan as JSON, for these arguments to the module."""
        self.write(**inputs)
        out = self.directory / "plan.tfplan"
        done = self.run("plan", "-input=false", "-no-color", f"-out={out}")
        assert done.returncode == 0, done.stdout + done.stderr
        shown = self.run("show", "-json", str(out))
        assert shown.returncode == 0, shown.stderr
        loaded: dict[str, Any] = json.loads(shown.stdout)
        return loaded

    def refused(self, **inputs: Any) -> str:
        """What the plan says when it refuses these arguments, with the lines joined."""
        self.write(**inputs)
        done = self.run("plan", "-input=false", "-no-color")
        assert done.returncode != 0, done.stdout
        return " ".join((done.stdout + done.stderr).split())


def created(shown: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What the plan creates, by address without the module and the index, then its values."""
    found: dict[str, dict[str, Any]] = {}
    for item in shown["resource_changes"]:
        if item.get("mode") == "managed" and item["change"]["actions"] == ["create"]:
            found[item["address"].removeprefix("module.relay.")] = item["change"]["after"] or {}
    return found

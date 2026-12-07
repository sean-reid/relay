"""infra/examples/existing-stack calls infra/relay from a stack with a VPC of its own. It must
validate and plan with OpenTofu and with Terraform, against the stand-in."""

import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest
from module_caller import IGNORED, RELEASE, created, environment, execute

from aws_sandbox import Sandbox
from relay_cloud import tofu
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, require_programs

pytestmark = pytest.mark.tofu


def require(binary: str) -> None:
    if shutil.which(binary) is None:
        if os.environ.get("RELAY_REQUIRE_TERRAFORM") == "1" or binary == "tofu":
            pytest.fail(f"{binary} is not installed")
        pytest.skip(f"{binary} is not installed")


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_the_example_validates_and_plans_with_each_program(
    world: tuple[Moto, Sandbox], tmp_path: Path, binary: str
) -> None:
    require_programs()
    require(binary)
    moto, sandbox = world
    stand_in = StandIn(moto.endpoint)
    for name in ("examples/existing-stack", "relay"):
        shutil.copytree(find() / "infra" / name, tmp_path / name, ignore=IGNORED)
    stack = tmp_path / "examples" / "existing-stack"
    package = tmp_path / "package.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("handler.py", "")
    values = tmp_path / "values.tfvars.json"
    values.write_text(
        json.dumps(
            {
                "owner_email": "owner@example.com",
                "controller_principal_arn": f"arn:aws:iam::{ACCOUNT}:user/owner",
                "api_artifact": {"filename": str(package)},
                "worker_release": RELEASE,
            }
        )
    )
    (stack / tofu.PROVIDER_OVERRIDE).write_text(
        tofu.provider_override(ACCOUNT, stand_in, ("us_east_1",))
    )
    env = environment(sandbox, stand_in, tmp_path / "data")

    def run(*args: str) -> str:
        done = execute(binary, stack, env, *args)
        assert done.returncode == 0, done.stderr + done.stdout[-2000:]
        return done.stdout

    run("init", "-input=false", "-no-color")
    run("validate", "-no-color")
    out = stack / "plan.tfplan"
    run("plan", "-input=false", "-no-color", f"-var-file={values}", f"-out={out}")
    shown: dict[str, Any] = json.loads(run("show", "-json", str(out)))

    made = created(shown)
    assert {"aws_vpc.app", "aws_subnet.relay", "aws_sns_topic.alarms"} <= set(made)
    assert "aws_instance.worker[0]" in made
    assert "aws_vpc.worker[0]" not in made
    assert "aws_sns_topic.notify_alarms[0]" not in made
    text = (stack / "main.tf").read_text()
    assert '"aws:SourceAccount"' in text
    assert ":alarm:*" in text
    assert made["aws_sns_topic_subscription.alarms_email"]["endpoint"] == "owner@example.com"
    assert made["aws_dynamodb_table.main"]["tags_all"]["stack"] == "existing-stack"

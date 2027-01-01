"""What the tests of `relay-cloud module` share."""

import json
import shutil
from pathlib import Path
from typing import Any

from module_caller import IGNORED, environment, execute

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket, module_block, module_record, tofu
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, Result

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
BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
HEADING = "Paste this into your Terraform or OpenTofu stack:"
CLOSING = "Apply it as usual, then, from this checkout, run:"


def block_of(result: Result) -> str:
    text = result.output.replace("\r\n", "\n")
    return text.split(HEADING + "\n\n", 1)[1].split("\n" + CLOSING, 1)[0]


def relay_parameters(moto: Moto) -> list[tuple[str, str]]:
    pages = moto.client("ssm").get_paginator("describe_parameters").paginate()
    return [
        (p["Name"], p["Type"])
        for page in pages
        for p in page["Parameters"]
        if p["Name"].startswith("/relay/")
    ]


def record_of(moto: Moto) -> dict[str, Any]:
    body = moto.client("s3").get_object(Bucket=BUCKET, Key=module_record.KEY)["Body"].read()
    loaded: dict[str, Any] = json.loads(body)
    return loaded


def sandbox_for(moto: Moto, home: Path) -> Sandbox:
    moto.reset()
    iam = moto.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(home, moto.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    return sandbox


def uncomment_providers(block: str) -> str:
    lines = block.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("# Use these two")) + 1
    end = next(i for i, line in enumerate(lines) if line.startswith('module "relay"'))
    lines[start:end] = [
        line[2:] if line.startswith("# ") else line.removeprefix("#") for line in lines[start:end]
    ]
    return "\n".join(lines) + "\n"


def with_worker_network(block: str, subnet: str, group: str) -> str:
    lines = [line for line in block.splitlines() if "worker_availability_zone" not in line]
    return (
        "\n".join(
            f'  worker_network = {{ subnet_id = "{subnet}", security_group_id = "{group}" }}'
            if line.startswith("  # worker_network = ")
            else line
            for line in lines
        )
        + "\n"
    )


def apply_block(moto: Moto, sandbox: Sandbox, block: str, tmp_path: Path) -> tuple[Path, str]:
    """Applies the printed block in a stack of its own with OpenTofu, against the stand-in, and
    returns the folder and what `tofu output -json relay` prints."""
    shutil.copytree(find().root / "infra" / "relay", tmp_path / "relay", ignore=IGNORED)
    stack = tmp_path / "stack"
    stack.mkdir()
    release = record_of(moto)["release"]
    text = uncomment_providers(block).replace(module_block.source(release), "../relay")
    (stack / "main.tf").write_text(text)
    stand_in = StandIn(moto.endpoint)
    (stack / tofu.PROVIDER_OVERRIDE).write_text(
        tofu.provider_override(ACCOUNT, stand_in, ("us_east_1",))
    )
    env = environment(sandbox, stand_in, tmp_path / "data")
    for args in (
        ("init", "-input=false", "-no-color"),
        ("apply", "-auto-approve", "-input=false", "-no-color"),
    ):
        done = execute("tofu", stack, env, *args)
        assert done.returncode == 0, done.stderr + done.stdout[-3000:]
    shown = execute("tofu", stack, env, "output", "-json", "relay")
    assert shown.returncode == 0, shown.stderr
    return stack, shown.stdout

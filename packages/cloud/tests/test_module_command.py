"""`relay-cloud module` on the stand-in: what it makes, the block it prints, and that the block
validates and plans with OpenTofu and with Terraform."""

import dataclasses
import json
import re
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest
from module_caller import IGNORED, created, environment, execute

from aws_sandbox import PROVIDER_KEY, REGION, Sandbox, make_sandbox
from relay_cloud import bucket, module_block, module_record, provider_key, settings, tofu
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import (
    ACCOUNT,
    Moto,
    Result,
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
BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
HEADING = "Paste this into your Terraform or OpenTofu stack:"
CLOSING = "Apply it as usual, then run: uv run relay-cloud finish"


@dataclasses.dataclass
class Made:
    moto: Moto
    sandbox: Sandbox
    first: Result
    block: str


def block_of(result: Result) -> str:
    text = result.output.replace("\r\n", "\n")
    return text.split(HEADING + "\n\n", 1)[1].split("\n" + CLOSING, 1)[0]


@pytest.fixture(scope="module")
def made(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Made:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("module") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    first = run_with_yes(sandbox, ARGS, command="module")
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    return Made(stand_in_server, sandbox, first, block_of(first) if first.code == 0 else "")


def cloud_dir(sandbox: Sandbox) -> Path:
    return sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-{REGION}-relay"


def test_it_shows_what_it_will_make_and_what_it_costs_before_it_does_anything(made: Made) -> None:
    assert made.first.code == 0, made.first.output
    text = made.first.output.replace("\r\n", "\n")
    shown = text.split("Type yes to go ahead")[0]
    assert f"State bucket: {BUCKET}, versioned, encrypted and private (1 to create)" in shown
    assert "API package: upload it (" in shown
    assert "Token function package: upload it (" in shown
    assert f"Provider key: after you type yes I store it at {provider_key.PARAMETER}" in shown
    assert "nothing removes them" in shown
    assert "Worker, while awake:" in shown
    assert "Nothing has been changed in AWS so far." in shown
    assert PROVIDER_KEY not in text


def test_it_makes_the_bucket_the_packages_the_key_and_a_record_with_no_secret(made: Made) -> None:
    s3 = made.moto.client("s3")
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert sorted(k.split("-")[0] for k in keys if k.startswith("artifacts/")) == [
        "artifacts/relay",
        "artifacts/relay",
    ]
    assert module_record.KEY in keys
    stored = s3.get_object(Bucket=BUCKET, Key=module_record.KEY)["Body"].read().decode()
    local = cloud_dir(made.sandbox) / module_record.LOCAL
    assert local.read_text() == stored
    assert stat.S_IMODE(local.stat().st_mode) == 0o600
    record = json.loads(stored)
    assert record["state_bucket"] == BUCKET
    assert record["api_artifact"]["s3_object_version"] in made.block
    assert PROVIDER_KEY not in stored + made.block
    parameter = made.moto.client("ssm").describe_parameters()["Parameters"]
    assert [(p["Name"], p["Type"]) for p in parameter] == [(provider_key.PARAMETER, "SecureString")]


def test_the_block_pins_the_source_and_keeps_secrets_and_the_optional_inputs_in_comments(
    made: Made,
) -> None:
    release = json.loads((cloud_dir(made.sandbox) / module_record.LOCAL).read_text())["release"]
    assert f'source = "{module_block.source(release)}"' in made.block
    assert 'alias  = "us_east_1"' in made.block
    for name in ("worker_network", "tags", "permissions_boundary_arn", "alarm_topic"):
        assert re.search(rf"^  # {name}\b", made.block, re.MULTILINE), name
    assert "secret" not in made.block.lower().replace("worker_ssm_parameters", "")


def test_running_it_again_prints_the_same_block_and_never_asks_for_the_key(made: Made) -> None:
    before = objects(made.moto)
    env = {k: v for k, v in made.sandbox.env.items() if k != "RELAY_TEST_KEY_ENV"}
    again = run_without_terminal(dataclasses.replace(made.sandbox, env=env), ARGS, command="module")
    assert again.code == 0, again.output
    assert block_of(again) == made.block
    assert "Type yes" not in again.output
    assert objects(made.moto) == before


def test_it_writes_a_file_and_never_overwrites_one(made: Made, tmp_path: Path) -> None:
    target = tmp_path / "relay.tf"
    done = run_without_terminal(made.sandbox, [*ARGS, "--out", str(target)], command="module")
    assert done.code == 0, done.output
    assert target.read_text() == made.block
    again = run_without_terminal(made.sandbox, [*ARGS, "--out", str(target)], command="module")
    assert again.code == 1
    assert "already exists, and I never overwrite a file" in again.output
    assert target.read_text() == made.block


def test_it_refuses_a_relay_it_did_not_make_and_one_that_up_set_up(made: Made) -> None:
    other = run_without_terminal(made.sandbox, [*ARGS, "--name-prefix", "other"], command="module")
    assert other.code == 1
    assert "already has a relay deployment that this command didn't make" in other.output
    s3 = made.moto.client("s3")
    settings.write(s3, BUCKET, settings.Settings(ACCOUNT, REGION, "relay", "o@example.com", "5"))
    try:
        up = run_without_terminal(made.sandbox, ARGS, command="module")
    finally:
        s3.delete_object(Bucket=BUCKET, Key="settings/platform.json")
    assert up.code == 1
    assert "that `up` set up" in up.output


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_the_block_validates_and_plans_with_each_program(
    made: Made, tmp_path: Path, binary: str
) -> None:
    if shutil.which(binary) is None:
        pytest.skip(f"{binary} is not installed")
    shutil.copytree(find() / "infra" / "relay", tmp_path / "relay", ignore=IGNORED)
    stack = tmp_path / "stack"
    stack.mkdir()
    release = json.loads((cloud_dir(made.sandbox) / module_record.LOCAL).read_text())["release"]
    local = made.block.replace(module_block.source(release), "../relay")
    assert local != made.block
    (stack / "main.tf").write_text(local)
    stand_in = StandIn(made.moto.endpoint)
    (stack / tofu.PROVIDER_OVERRIDE).write_text(
        tofu.provider_override(ACCOUNT, stand_in, ("us_east_1",))
    )
    env = environment(made.sandbox, stand_in, tmp_path / "data")

    def run(*args: str) -> str:
        done = execute(binary, stack, env, *args)
        assert done.returncode == 0, done.stderr + done.stdout[-2000:]
        return done.stdout

    run("fmt", "-check", "-diff", "main.tf")
    run("init", "-input=false", "-no-color")
    run("validate", "-no-color")
    out = stack / "plan.tfplan"
    run("plan", "-input=false", "-no-color", f"-out={out}")
    shown: dict[str, Any] = json.loads(run("show", "-json", str(out)))
    made_here = created(shown)
    assert "aws_instance.worker[0]" in made_here
    assert made_here["aws_lambda_function.api"]["s3_bucket"] == BUCKET
    declared = {
        name
        for path in (find() / "infra" / "relay").glob("*.tf")
        for name in re.findall(r'^output "(\w+)"', path.read_text(), re.MULTILINE)
    }
    assert set(module_block.FINISH_OUTPUTS) <= declared

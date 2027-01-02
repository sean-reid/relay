"""A stack the printed block was applied in, for the tests of `finish`: made once for a file."""

import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from module_caller import environment, execute, require
from module_run import ARGS, apply_block, block_of, sandbox_for

from aws_sandbox import REGION, Sandbox
from relay_cloud.standin import StandIn
from stand_in_world import MAIN, Moto, require_programs, run_with_yes

EMAIL = "owner@example.com"
FINISH = ["--profile", "stand-in", "--region", REGION, "--github-app", "skip"]


@dataclasses.dataclass
class Applied:
    moto: Moto
    sandbox: Sandbox
    stack: Path
    outputs: Path
    values: dict[str, Any]
    plan_code: int
    data: Path


def plan_code(applied_stack: Path, moto: Moto, sandbox: Sandbox, data: Path) -> int:
    env = environment(sandbox, StandIn(moto.endpoint), data)
    done = execute(
        "tofu", applied_stack, env, "plan", "-detailed-exitcode", "-input=false", "-no-color"
    )
    assert done.returncode in (0, 2), done.stderr + done.stdout[-2000:]
    return done.returncode


def finish_args(file: Path | str) -> list[str]:
    return [*FINISH, "--outputs", str(file)]


def user_exists(applied: Applied) -> bool:
    pool = applied.values["user_pool_id"]
    found = applied.moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"]
    return any(a["Value"] == EMAIL for u in found for a in u["Attributes"])


def dashboard_files(applied: Applied) -> int:
    listed = applied.moto.client("s3").list_objects_v2(Bucket=applied.values["dashboard_bucket"])
    return int(listed.get("KeyCount", 0))


def env_files(applied: Applied) -> list[Path]:
    return sorted((applied.sandbox.home / ".relay").glob("env*"))


def finish(applied: Applied) -> None:
    """Runs `finish` unless an earlier case has left the install finished."""
    if user_exists(applied) and dashboard_files(applied) and env_files(applied):
        return
    done = run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert done.code == 0, done.output[-3000:]


def undo(applied: Applied) -> None:
    """What `finish` does, taken back, so the next case starts where the first one did."""
    moto, values = applied.moto, applied.values
    cognito = moto.client("cognito-idp")
    if user_exists(applied):
        cognito.admin_delete_user(UserPoolId=values["user_pool_id"], Username=EMAIL)
    s3, bucket = moto.client("s3"), values["dashboard_bucket"]
    for item in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=item["Key"])
    for path in env_files(applied):
        path.unlink()


def make_applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    require_programs()
    require("tofu")
    tmp = tmp_path_factory.mktemp("finish")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    stack, text = apply_block(stand_in_server, sandbox, block_of(first), tmp)
    outputs = tmp / "outputs.json"
    outputs.write_text(text)
    code = plan_code(stack, stand_in_server, sandbox, tmp / "data")
    return Applied(stand_in_server, sandbox, stack, outputs, json.loads(text), code, tmp / "data")


def run_with_input(
    applied: Applied, args: list[str], text: str
) -> subprocess.CompletedProcess[str]:
    """The command with the outputs on standard input and no terminal at all."""
    return subprocess.run(
        [sys.executable, str(MAIN), applied.moto.endpoint, "-", "finish", *args],
        input=text,
        capture_output=True,
        text=True,
        env=applied.sandbox.env,
        start_new_session=True,
        timeout=900,
        check=False,
    )

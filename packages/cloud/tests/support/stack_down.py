"""What the tests of `down` on a stack's install share: the stack the printed block was applied in,
`down` and the stack's own commands run against it, and what they leave in the stand-in."""

import subprocess
from typing import Any

import pytest
from botocore.exceptions import ClientError
from down_world import CONFIRM
from finish_world import Applied, finish_args, make_applied
from module_caller import environment, execute
from module_run import BUCKET

from relay_cloud import removal
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, run_with_yes, run_without_terminal

PROFILE = ["--profile", "stand-in", "--region", "us-west-2"]
CALLER = 'module "relay" {\n  source = "./relay"\n}\n'
HOME_FOLDER = f"{ACCOUNT}-us-west-2-relay"


def fresh(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory, *, finished: bool = False
) -> Applied:
    """A stack the block was applied in, and with `finished` the install `finish` completes."""
    applied = make_applied(stand_in_server, tmp_path_factory)
    if finished:
        done = run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish")
        assert done.code == 0, done.output[-3000:]
    return applied


def outputs_of(applied: Applied) -> list[str]:
    return ["--outputs", str(applied.outputs)]


def snapshot(moto: Moto, applied: Applied) -> dict[str, Any]:
    values = applied.values
    held = moto.client("lambda").get_function_concurrency(FunctionName="relay-lifecycle")
    return {
        "rule": moto.client("events").describe_rule(Name="relay-lifecycle-schedule")["State"],
        "concurrency": held.get("ReservedConcurrentExecutions"),
        "table": moto.client("dynamodb").describe_table(TableName=values["table_name"])["Table"][
            "DeletionProtectionEnabled"
        ],
        "pool": moto.client("cognito-idp").describe_user_pool(UserPoolId=values["user_pool_id"])[
            "UserPool"
        ]["DeletionProtection"],
    }


def marker_of(moto: Moto) -> removal.Marker | None:
    return removal.read(moto.client("s3"), BUCKET, ACCOUNT)


def machine(moto: Moto, applied: Applied) -> str:
    found = moto.client("ec2").describe_instances(
        InstanceIds=[applied.values["worker_instance_id"]]
    )
    return str(found["Reservations"][0]["Instances"][0]["State"]["Name"])


def data_buckets(moto: Moto) -> list[str]:
    names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    return [n for n in names if n != BUCKET]


def down(applied: Applied, *args: str, stop: str | None = None) -> Any:
    return run_without_terminal(
        applied.sandbox, [*PROFILE, *CONFIRM, *args], stop_after=stop, command="down"
    )


def stack_run(applied: Applied, *args: str) -> subprocess.CompletedProcess[str]:
    env = environment(applied.sandbox, StandIn(applied.moto.endpoint), applied.data)
    return execute("tofu", applied.stack, env, *args, "-no-color", "-input=false")


def applied_ok(applied: Applied, *args: str) -> None:
    done = stack_run(applied, "apply", "-auto-approve", *args)
    assert done.returncode == 0, done.stdout[-2500:] + done.stderr


def without_the_block(applied: Applied) -> None:
    """The owner takes the module block out of the stack and applies."""
    text = (applied.stack / "main.tf").read_text()
    (applied.stack / "main.tf").write_text(text[: text.index('module "relay"')])
    applied_ok(applied)


def gone(moto: Moto) -> bool:
    try:
        moto.client("s3").head_bucket(Bucket=BUCKET)
    except ClientError:
        return True
    return False

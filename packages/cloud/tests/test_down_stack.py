"""`down` for an install the owner's own Terraform or OpenTofu stack looks after: the real
commands, real OpenTofu applying the block `module` printed in a stack of its own, the stand-in.

What a stack does when the whole block is removed is shown first on a small stack of its own,
with OpenTofu and with Terraform. Then the install goes through its removal: a cancel and the
stack's plan, an apply that leaves the block in, the removal, and the stack's apply without it."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from down_world import CONFIRM, left, pool_settings, versions
from finish_world import Applied, finish_args, make_applied, plan_code
from module_caller import environment, execute
from module_run import ARGS, BUCKET, apply_block, block_of, sandbox_for

from relay_cloud import down_params, removal
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

PROTECTED = """
resource "terraform_data" "kept" {
  input = "data"

  lifecycle {
    prevent_destroy = true
  }
}
"""
CALLER = 'module "relay" {\n  source = "./relay"\n}\n'


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_removing_the_whole_block_is_the_one_way_past_prevent_destroy(
    tmp_path: Path, binary: str
) -> None:
    """prevent_destroy guards a resource that is still in the configuration. With the module
    block gone, the resource is gone from the configuration too, and the apply destroys it."""
    if shutil.which(binary) is None:
        pytest.skip(f"{binary} is not installed")
    (tmp_path / "relay").mkdir()
    (tmp_path / "relay" / "main.tf").write_text(PROTECTED)
    (tmp_path / "main.tf").write_text(CALLER)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [binary, *args, "-no-color"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "CHECKPOINT_DISABLE": "1"},
            check=False,
            timeout=300,
        )

    assert run("init", "-input=false").returncode == 0
    assert run("apply", "-auto-approve", "-input=false").returncode == 0
    refused = run("apply", "-destroy", "-auto-approve", "-input=false")
    assert refused.returncode != 0
    assert "prevent_destroy" in refused.stderr
    (tmp_path / "main.tf").write_text("")
    done = run("apply", "-auto-approve", "-input=false")
    assert done.returncode == 0, done.stderr
    assert "1 destroyed" in done.stdout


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
        applied.sandbox,
        ["--profile", "stand-in", "--region", "us-west-2", *CONFIRM, *args],
        stop_after=stop,
        command="down",
    )


def stack_run(applied: Applied, *args: str) -> subprocess.CompletedProcess[str]:
    env = environment(applied.sandbox, StandIn(applied.moto.endpoint), applied.data)
    return execute("tofu", applied.stack, env, *args, "-no-color", "-input=false")


def applied_ok(applied: Applied, *args: str) -> None:
    done = stack_run(applied, "apply", "-auto-approve", *args)
    assert done.returncode == 0, done.stdout[-2500:] + done.stderr


def gone(moto: Moto) -> bool:
    try:
        moto.client("s3").head_bucket(Bucket=BUCKET)
    except ClientError:
        return True
    return False


def test_a_stack_that_never_applied_the_block_is_removed_with_the_bucket_the_key_and_the_files(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("never")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    ssm = stand_in_server.client("ssm")
    assert down_params.SECRETS[0] in set(down_params.names(ssm))
    done = run_without_terminal(
        sandbox, ["--profile", "stand-in", "--region", "us-west-2", *CONFIRM], command="down"
    )
    assert done.code == 0, done.output[-3000:]
    assert "Your stack has none of the block in the account" in done.output
    assert "Removed. I checked " in done.output
    assert gone(stand_in_server)
    assert set(down_params.names(ssm)) == set()
    assert not (sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-us-west-2-relay").exists()


def test_an_install_in_a_stack_is_cancelled_removed_and_left_to_the_stack_to_destroy(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> None:
    applied = make_applied(stand_in_server, tmp_path_factory)
    moto, values = applied.moto, applied.values
    finished = run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert finished.code == 0, finished.output[-3000:]
    outputs = ["--outputs", str(applied.outputs)]
    home = applied.sandbox.home / ".relay"
    before = snapshot(moto, applied)
    baseline = plan_code(applied.stack, moto, applied.sandbox, applied.data)
    assert (home / "env").exists()

    mark = len(moto.writes())
    asked = down(applied)
    assert asked.code == 1, asked.output[-2000:]
    said = " ".join(asked.output.split())
    assert "relay-cloud down --outputs -" in said
    assert "run the apply again until it succeeds" in said
    assert "deletion protection of the table and of the user pool" in said
    assert moto.writes()[mark:] == []

    wrong = run_without_terminal(
        applied.sandbox,
        [
            "--profile",
            "stand-in",
            "--region",
            "us-west-2",
            "--confirm-account",
            "999999999999",
            *outputs,
        ],
        command="down",
    )
    assert wrong.code == 1, wrong.output[-2000:]
    assert "That wasn't the account number, so I changed nothing." in wrong.output
    assert moto.writes()[mark:] == []
    assert marker_of(moto) is None

    other = json.loads(applied.outputs.read_text())
    other["dashboard_distribution_id"] = "EZZZZZZZZZZZZ"
    elsewhere = applied.outputs.with_name("elsewhere.json")
    elsewhere.write_text(json.dumps(other))
    foreign = down(applied, "--outputs", str(elsewhere))
    assert foreign.code == 1, foreign.output[-2000:]
    assert "are from another install" in foreign.output
    assert moto.writes()[mark:] == []

    ssm = moto.client("ssm")
    held = ssm.get_parameter(Name="/relay/config/inputs_bucket")["Parameter"]["Value"]
    try:
        ssm.put_parameter(
            Name="/relay/config/inputs_bucket", Value="relay-inputs-ffffffff", Overwrite=True
        )
        different = down(applied, *outputs)
        ssm.delete_parameter(Name="/relay/config/inputs_bucket")
        missing = down(applied, *outputs)
    finally:
        ssm.put_parameter(
            Name="/relay/config/inputs_bucket", Value=held, Type="String", Overwrite=True
        )
    assert different.code == 1
    assert "says relay-inputs-ffffffff" in different.output
    assert missing.code == 1
    assert "/relay/config/inputs_bucket is not there" in missing.output
    assert marker_of(moto) is None
    assert [c for c in moto.writes()[mark:] if not c["action"].startswith("ssm:")] == []
    assert versions(moto, values["dashboard_bucket"]) > 0
    pool_before = pool_settings(moto, values["user_pool_id"])

    cut = down(applied, *outputs, stop="protections")
    assert cut.code == 3, cut.output[-3000:]
    assert "Your stack deletes this when you take the module block out of it" in cut.output
    assert "I can't destroy" not in cut.output
    assert snapshot(moto, applied)["rule"] == "DISABLED"
    cancelled = down(applied, "--cancel")
    assert cancelled.code == 0, cancelled.output
    assert "Your stack's next apply puts back what the removal turned off." in cancelled.output
    assert "apply once more" in cancelled.output
    assert marker_of(moto) is None
    status = run_without_terminal(
        applied.sandbox, ["--profile", "stand-in", "--region", "us-west-2"], command="status"
    )
    assert "half done" not in status.output
    updating = run_without_terminal(
        applied.sandbox, ["--profile", "stand-in", "--region", "us-west-2"], command="update"
    )
    assert "being removed" not in updating.output
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == 2
    shown = stack_run(applied, "plan").stdout
    assert "aws_cloudwatch_event_rule" in shown
    applied_ok(applied)
    assert snapshot(moto, applied) == before
    # The pool's update resets the authenticator app, so one more apply sets it again.
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == 2
    applied_ok(applied)
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == baseline
    moto.client("ec2").start_instances(InstanceIds=[values["worker_instance_id"]])

    first = down(applied, *outputs)
    assert first.code == 3, first.output[-3000:]
    assert "Delete the module block that calls relay" in first.output
    assert snapshot(moto, applied) == {
        "rule": "DISABLED",
        "concurrency": 0,
        "table": False,
        "pool": "INACTIVE",
    }
    assert machine(moto, applied) == "stopped"
    after = pool_settings(moto, values["user_pool_id"])
    assert after == pool_before
    assert pool_before["sent"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert pool_before["authenticator"]["SoftwareTokenMfaConfiguration"] == {"Enabled": True}
    half = run_without_terminal(
        applied.sandbox, ["--profile", "stand-in", "--region", "us-west-2"], command="status"
    )
    assert "A removal of this install is half done." in half.output
    assert len(data_buckets(moto)) == 4
    assert [versions(moto, b) for b in data_buckets(moto)] == [0] * 4

    refused = down(applied, "--cancel")
    assert refused.code == 1
    assert "can no longer be cancelled" in refused.output

    mark = len(moto.writes())
    waiting = down(applied)
    assert waiting.code == 1, waiting.output[-3000:]
    assert "Not gone yet:" in waiting.output
    assert "has not happened, or it did not finish" in " ".join(waiting.output.split())
    assert moto.writes()[mark:] == []
    moto.deny("dynamodb:DescribeTable")
    try:
        denied = down(applied)
    finally:
        moto.allow("dynamodb:DescribeTable")
    assert denied.code == 1, denied.output[-2000:]
    assert "I couldn't check what is left" in denied.output
    assert moto.writes()[mark:] == []
    destroy = stack_run(applied, "apply", "-destroy", "-auto-approve")
    assert destroy.returncode != 0
    assert "prevent_destroy" in destroy.stderr

    applied_ok(applied)
    assert snapshot(moto, applied)["rule"] == "ENABLED"
    again = down(applied)
    assert again.code == 3, again.output[-3000:]
    assert "put back the schedule that wakes the worker" in again.output
    assert snapshot(moto, applied)["rule"] == "DISABLED"
    assert snapshot(moto, applied)["table"] is False

    text = (applied.stack / "main.tf").read_text()
    (applied.stack / "main.tf").write_text(text[: text.index('module "relay"')])
    removed = stack_run(applied, "apply", "-auto-approve")
    assert removed.returncode == 0, removed.stderr + removed.stdout[-2000:]
    assert left(moto)["tables"] == []
    assert left(moto)["functions"] == []
    assert left(moto)["pools"] == []

    final = down(applied)
    assert final.code == 0, final.output[-3000:]
    assert "Removed. I checked " in final.output
    assert gone(moto)
    assert not (home / "env").exists()
    assert not (home / "cloud" / f"{ACCOUNT}-us-west-2-relay").exists()


def test_a_block_applied_after_a_removal_began_with_nothing_is_taken_over_from_its_outputs(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("since")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    moto = stand_in_server
    args = ["--profile", "stand-in", "--region", "us-west-2", *CONFIRM]
    began = run_without_terminal(sandbox, args, stop_after="emptied", command="down")
    assert began.code == 3, began.output[-3000:]
    held = marker_of(moto)
    assert held is not None
    assert held.things == []

    stack, text = apply_block(moto, sandbox, block_of(first), tmp)
    outputs = tmp / "outputs.json"
    outputs.write_text(text)
    blind = run_without_terminal(sandbox, args, command="down")
    assert blind.code == 1, blind.output[-2000:]
    assert "now something of it is" in " ".join(blind.output.split())
    marker = marker_of(moto)
    assert marker is not None
    assert marker.things == []

    taken = run_without_terminal(sandbox, [*args, "--outputs", str(outputs)], command="down")
    assert taken.code == 3, taken.output[-3000:]
    assert "I added them" in taken.output
    assert "Delete the module block that calls relay" in taken.output
    marker = marker_of(moto)
    assert marker is not None
    assert ["aws_dynamodb_table", "relay-main"] in marker.things
    assert marker.cli_env
    values = json.loads(text)
    assert [versions(moto, b) for b in data_buckets(moto)] == [0] * 4
    assert versions(moto, values["dashboard_bucket"]) == 0

    again = run_without_terminal(sandbox, [*args, "--outputs", str(outputs)], command="down")
    assert again.code == 1, again.output[-2000:]
    assert "Not gone yet" in again.output
    assert stack.exists()

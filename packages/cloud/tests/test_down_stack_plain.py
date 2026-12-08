"""`down` for a stack's install, the cases that need no applied block, or only a small one: what a
stack does when the whole block is removed (OpenTofu and Terraform), an install `module` began and
the stack never applied, and a block applied after a removal began with nothing."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from down_world import CONFIRM, versions
from module_run import ARGS, apply_block, block_of, sandbox_for
from stack_down import CALLER, HOME_FOLDER, PROFILE, data_buckets, gone, marker_of

from relay_cloud import down_params
from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

PROTECTED = """
resource "terraform_data" "kept" {
  input = "data"

  lifecycle {
    prevent_destroy = true
  }
}
"""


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


def test_a_stack_that_never_applied_the_block_is_removed_with_the_bucket_the_key_and_the_files(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("never")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    ssm = stand_in_server.client("ssm")
    assert down_params.SECRETS[0] in set(down_params.names(ssm))
    done = run_without_terminal(sandbox, [*PROFILE, *CONFIRM], command="down")
    assert done.code == 0, done.output[-3000:]
    assert "Your stack has none of the block in the account" in done.output
    assert "Removed. I checked " in done.output
    assert gone(stand_in_server)
    assert set(down_params.names(ssm)) == set()
    assert not (sandbox.home / ".relay" / "cloud" / HOME_FOLDER).exists()


def test_a_block_applied_after_a_removal_began_with_nothing_is_taken_over_from_its_outputs(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("since")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    moto = stand_in_server
    args = [*PROFILE, *CONFIRM]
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
    assert "I add them after the account number" in taken.output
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

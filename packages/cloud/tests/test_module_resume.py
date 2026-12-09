"""`relay-cloud module` stopped at each step, refused or answered no: the same command again finishes
what it began, and a refusal or a no changes nothing. Each test starts from an empty account."""

from pathlib import Path

import pytest
from github_stand_in import shared_github
from module_run import ARGS, BUCKET, block_of, record_of, relay_parameters

from aws_sandbox import Sandbox
from relay_cloud import module_block, module_record, provider_key
from stand_in_world import (
    Moto,
    require_programs,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

STEPS = ["bucket", "packages", "record", "secrets"]


@pytest.mark.parametrize("step", STEPS)
def test_a_run_stopped_after_each_step_is_finished_by_the_same_command_again(
    world: tuple[Moto, Sandbox], step: str
) -> None:
    require_programs()
    moto, sandbox = world
    stopped = run_with_yes(sandbox, ARGS, stop_after=step, command="module")
    assert stopped.code == 3, stopped.output[-2000:]
    done = run_with_yes(sandbox, ARGS, command="module")
    assert done.code == 0, done.output[-3000:]
    block = block_of(done)
    assert f'source = "{module_block.source(record_of(moto)["release"])}"' in block
    again = run_without_terminal(sandbox, ARGS, command="module")
    assert again.code == 0, again.output
    assert block_of(again) == block
    assert relay_parameters(moto) == [(provider_key.PARAMETER, "SecureString")]


def test_answering_no_leaves_the_account_as_it_was(world: tuple[Moto, Sandbox]) -> None:
    require_programs()
    moto, sandbox = world
    done = run_with_yes(sandbox, ARGS, answer="no", command="module")
    assert done.code == 1, done.output[-2000:]
    assert "You didn't type yes, so I changed nothing." in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []
    assert relay_parameters(moto) == []


def test_a_key_variable_that_is_not_set_stops_before_anything_is_made(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    done = run_without_terminal(
        sandbox, [*ARGS, "--provider-key-env", "NO_SUCH_VARIABLE"], command="module"
    )
    assert done.code == 1, done.output
    assert "The environment variable NO_SUCH_VARIABLE is not set" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_folder_for_the_file_that_is_not_there_stops_before_anything_is_made(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    target = tmp_path / "missing" / "relay.tf"
    done = run_without_terminal(sandbox, [*ARGS, "--out", str(target)], command="module")
    assert done.code == 1, done.output
    assert "is not there, so I can't write" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []
    assert not target.exists()


def test_a_commit_that_is_not_on_main_stops_before_the_screen(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    github = shared_github()
    github.default = "ahead"
    try:
        done = run_with_yes(sandbox, ARGS, command="module")
    finally:
        github.default = "identical"
    assert done.code == 1, done.output[-2000:]
    assert "which is not on sean-reid/relay main" in done.output
    assert "Type yes" not in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_key_that_could_not_be_stored_is_stored_by_the_same_command_again(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    moto.drop("ssm:PutParameter")
    try:
        failed = run_with_yes(sandbox, ARGS, command="module")
    finally:
        moto.undrop("ssm:PutParameter")
    assert failed.code == 1, failed.output[-2000:]
    assert "Parameter Store" in failed.output
    assert module_record.KEY in [
        o["Key"] for o in moto.client("s3").list_objects_v2(Bucket=BUCKET)["Contents"]
    ]
    moto.client("ssm").delete_parameter(Name=provider_key.PARAMETER)
    done = run_with_yes(sandbox, ARGS, command="module")
    assert done.code == 0, done.output[-3000:]
    assert relay_parameters(moto) == [(provider_key.PARAMETER, "SecureString")]
    assert module_block.source(record_of(moto)["release"]) in block_of(done)

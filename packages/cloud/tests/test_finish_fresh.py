"""`relay-cloud finish` where the block has not been applied, or `module` has not been run: it says
so, in one sentence, and changes nothing. Each test starts from an empty account."""

import json
from pathlib import Path

import pytest
from module_run import ARGS, record_of, relay_parameters
from sample_outputs import outputs_of

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, require_programs, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

FINISH = ["--profile", "stand-in", "--region", REGION, "--github-app", "skip"]


def test_a_block_that_was_not_applied_is_said_so_and_nothing_changes(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS, command="module").code == 0
    file = tmp_path / "outputs.json"
    file.write_text(json.dumps(outputs_of(record_of(moto)["zone"])))
    done = run_without_terminal(sandbox, [*FINISH, "--outputs", str(file)], command="finish")
    assert done.code == 1, done.output
    said = " ".join(done.output.split())
    assert "the block is not applied here yet" in said
    assert "I changed nothing." in said
    assert relay_parameters(moto) == [("/relay/secrets/provider-api-key", "SecureString")]


def test_without_a_record_it_says_to_run_module_first(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    file = tmp_path / "outputs.json"
    file.write_text(json.dumps(outputs_of("us-west-2a")))
    done = run_without_terminal(sandbox, [*FINISH, "--outputs", str(file)], command="finish")
    assert done.code == 1, done.output
    assert "`module` has not been run here" in " ".join(done.output.split())
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_file_that_is_not_there_is_named(world: tuple[Moto, Sandbox], tmp_path: Path) -> None:
    require_programs()
    _, sandbox = world
    done = run_without_terminal(
        sandbox, [*FINISH, "--outputs", str(tmp_path / "missing.json")], command="finish"
    )
    assert done.code == 1, done.output
    assert "I couldn't read" in done.output
    assert "missing.json" in done.output

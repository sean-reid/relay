"""`relay-cloud module` stopped at each step, and answered no: the same command again finishes
what it began, and a no changes nothing. Each test starts from an empty account."""

import pytest
from module_run import ARGS, block_of, record_of, relay_parameters

from aws_sandbox import Sandbox
from relay_cloud import module_block, provider_key
from stand_in_world import Moto, require_programs, run_with_yes, run_without_terminal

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

"""An install of this checkout whose state sits at the addresses before infra/relay, then `up` with
nothing else to change: the state moves under module.relay and AWS is left as it was."""

import subprocess

import pytest
from old_addresses import assert_no_changes, install_at_old_addresses, modules_of_moved, put_back
from old_install import (
    ARGS,
    NOTICE,
    STATE_BUCKET,
    UP_SCREEN,
    Installed,
    only_state_written,
)
from stand_in_state import Standard

from relay_cloud.standin import StandIn
from stand_in_world import (
    Terminal,
    objects,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def installed(standard: Standard) -> Installed:
    return install_at_old_addresses(standard)


def test_the_plan_of_the_install_is_the_moves_and_nothing_else(installed: Installed) -> None:
    terminal = Terminal(installed.sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert UP_SCREEN in terminal.output
    for other in ("Platform: ", "Infrastructure"):
        assert other not in terminal.output, other
    assert_no_changes(terminal.output)
    terminal.send("no")
    declined = terminal.finish()
    assert declined.code == 1, declined.output[-2000:]
    assert modules_of_moved(installed.moto) == {None}
    only_state_written(installed)


def test_a_forced_stop_in_the_middle_of_the_move_leaves_the_state_and_aws_as_they_were(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.hold("s3:PutState")
    terminal = Terminal(installed.sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    assert UP_SCREEN in terminal.output
    assert NOTICE not in terminal.output
    terminal.send("yes")
    terminal.wait_for(NOTICE)
    moto.wait_held("s3:PutState")
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    terminal.send("\x03")
    terminal.wait_for("Stopping OpenTofu now")
    terminal.send("\x03")
    cut = terminal.finish()
    moto.release("s3:PutState", abandon=True)
    assert cut.code == 130, cut.output[-3000:]
    assert modules_of_moved(moto) == {None}
    only_state_written(installed)

    blocked = run_with_yes(installed.sandbox, ARGS)
    assert blocked.code == 1, blocked.output[-3000:]
    unlock = next(line.strip() for line in blocked.output.splitlines() if "force-unlock" in line)
    done = subprocess.run(
        unlock,
        shell=True,
        input="yes\n",
        env={**installed.sandbox.env, **StandIn(moto.endpoint).tofu_env()},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_run_after_that_says_what_it_does_then_moves_the_state_and_changes_nothing_else(
    installed: Installed,
) -> None:
    moto = installed.moto
    done = run_with_yes(installed.sandbox, ARGS)
    assert done.code == 0, done.output[-4000:]
    assert done.output.index(UP_SCREEN) < done.output.index("Type yes to go ahead")
    assert done.output.index("Type yes to go ahead") < done.output.index(NOTICE)
    assert done.output.index(NOTICE) < done.output.index("The state is up to date.")
    assert "Nothing to change" in done.output
    assert modules_of_moved(moto) == {"module.relay"}
    only_state_written(installed)


def test_one_ctrl_c_lets_the_move_finish_and_the_run_after_it_finds_none_left(
    installed: Installed,
) -> None:
    moto = installed.moto
    put_back(installed)
    moto.hold("s3:PutState")
    terminal = Terminal(installed.sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for(NOTICE)
    moto.wait_held("s3:PutState")
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    moto.release("s3:PutState")
    cut = terminal.finish()
    assert cut.code == 130, cut.output[-3000:]
    assert modules_of_moved(moto) == {"module.relay"}
    only_state_written(installed)

    again = run_with_yes(installed.sandbox, ARGS)
    assert again.code == 0, again.output[-3000:]
    assert NOTICE not in again.output
    assert "Nothing to change" in again.output
    only_state_written(installed)


def test_a_move_with_another_change_is_shown_and_asked_before_the_state_is_touched(
    installed: Installed,
) -> None:
    moto = installed.moto
    put_back(installed)
    changed = [*ARGS[:-1], "9"]
    terminal = Terminal(installed.sandbox, changed)
    terminal.wait_for("Type yes to go ahead")
    assert NOTICE not in terminal.output
    assert "Updating the addresses" not in terminal.output
    assert UP_SCREEN in terminal.output
    assert "Platform: " in terminal.output
    assert modules_of_moved(moto) == {None}
    terminal.send("no")
    declined = terminal.finish()
    assert declined.code == 1, declined.output[-2000:]
    assert modules_of_moved(moto) == {None}
    only_state_written(installed)

    done = run_with_yes(installed.sandbox, changed)
    assert done.code == 0, done.output[-3000:]
    assert NOTICE not in done.output
    assert modules_of_moved(moto) == {"module.relay"}


def test_module_refuses_the_account_of_an_install_up_made(installed: Installed) -> None:
    before = objects(installed.moto)
    done = run_without_terminal(installed.sandbox, ARGS, command="module")
    assert done.code == 1, done.output
    assert "belongs to an install `up` set up" in " ".join(done.output.split())
    assert objects(installed.moto) == before


def test_an_install_from_before_the_owner_object_is_up_s_for_both_commands(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    s3.delete_object(Bucket=STATE_BUCKET, Key="settings/owner.json")
    refused = run_without_terminal(installed.sandbox, ARGS, command="module")
    assert refused.code == 1
    assert "belongs to an install `up` set up" in " ".join(refused.output.split())
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=STATE_BUCKET)["Contents"]]
    assert "settings/owner.json" not in keys
    again = run_with_yes(installed.sandbox, ARGS)
    assert again.code == 0, again.output[-2000:]

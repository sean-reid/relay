"""`update` and a run without a terminal on an install of this checkout whose state sits at the
addresses before infra/relay: the plan is the moves alone."""

import pytest
from old_addresses import assert_no_changes, install_at_old_addresses, modules_of_moved, put_back
from old_install import ARGS, NOTICE, UPDATE_SCREEN, Installed
from stand_in_state import Standard

from aws_sandbox import REGION
from stand_in_world import run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

UPDATE = ["--profile", "stand-in", "--region", REGION]


@pytest.fixture(scope="module")
def installed(standard: Standard) -> Installed:
    return install_at_old_addresses(standard)


def test_update_moves_the_addresses_and_asks_nothing_for_it(installed: Installed) -> None:
    put_back(installed)
    done = run_with_yes(installed.sandbox, UPDATE, command="update")
    assert done.code == 0, done.output[-3000:]
    assert done.output.index(UPDATE_SCREEN) < done.output.index(NOTICE)
    assert_no_changes(done.output)
    assert modules_of_moved(installed.moto) == {"module.relay"}
    again = run_with_yes(installed.sandbox, UPDATE, command="update")
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output
    assert UPDATE_SCREEN not in again.output


@pytest.mark.parametrize("command", ["up", "update"])
def test_a_move_that_is_all_there_is_is_refused_without_a_terminal_and_the_state_stays(
    installed: Installed, command: str
) -> None:
    put_back(installed)
    args = ARGS if command == "up" else UPDATE
    mark = len(installed.moto.writes())
    done = run_without_terminal(installed.sandbox, args, command=command)
    assert done.code == 1, done.output[-2000:]
    assert "no terminal to type yes in" in " ".join(done.output.split())
    assert NOTICE not in done.output
    assert modules_of_moved(installed.moto) == {None}
    assert installed.moto.writes()[mark:] == []

"""What happens when something else moves while `update` runs: a worker that wakes, an alias that
someone else moved, and a rollback that fails."""

import pytest
from update_support import (
    API,
    ARGS,
    LIFECYCLE,
    NOTIFY,
    ORDER,
    RELEASE,
    TOKEN,
    Installed,
    machine_id,
    release_parameter,
    settled,
    update,
)

from stand_in_world import Terminal

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_a_worker_that_wakes_before_the_api_moves_stops_the_update_where_it_is(
    installed: Installed,
) -> None:
    moto = installed.moto
    ec2 = moto.client("ec2")
    with moto.hold_only("ssm:PutParameter", RELEASE):
        terminal = Terminal(installed.sandbox, ARGS, command="update")
        terminal.wait_for("Type yes to go ahead")
        terminal.send("yes")
        moto.wait_held("ssm:PutParameter", reading=terminal)
        ec2.start_instances(InstanceIds=[machine_id(moto)])
        moto.release("ssm:PutParameter")
    done = terminal.finish()
    out = done.output.replace("\r", "")
    ec2.stop_instances(InstanceIds=[machine_id(moto)])
    assert done.code == 1, out[-3000:]
    assert "I stopped before moving the API" in out
    assert f"  Notify function     at {installed.head[:12]}" in out
    assert "  API                 BEHIND" in out
    assert f"The worker's release is set to {installed.head[:12]}, and I left it" in out
    assert "once the worker has stopped" in out
    settled(installed, {TOKEN: True, LIFECYCLE: True, NOTIFY: True, API: False})
    assert release_parameter(moto) == installed.head
    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))


def test_an_alias_moved_by_something_else_stops_the_update_with_a_clear_sentence(
    installed: Installed,
) -> None:
    moto = installed.moto
    lam = moto.client("lambda")
    kept = lam.get_function_configuration(FunctionName=LIFECYCLE, Qualifier="live")
    lam.update_function_configuration(
        FunctionName=LIFECYCLE, Environment={"Variables": kept["Environment"]["Variables"]}
    )
    # The apply publishes versions too; only the move changes code, after it has read the alias.
    with moto.hold_only("lambda:UpdateFunctionCode", NOTIFY):
        terminal = Terminal(installed.sandbox, ARGS, command="update")
        terminal.wait_for("Type yes to go ahead")
        terminal.send("yes")
        moto.wait_held("lambda:UpdateFunctionCode", reading=terminal)
        lam.update_alias(FunctionName=NOTIFY, Name="live", FunctionVersion=installed.old[NOTIFY])
        moto.release("lambda:UpdateFunctionCode")
    done = terminal.finish()
    assert done.code == 1, done.output[-3000:]
    assert "was changed by something else while I was moving it" in done.output
    assert release_parameter(moto) == installed.base


def test_a_rollback_that_fails_prints_the_command_that_does_it_by_hand(
    installed: Installed,
) -> None:
    moto = installed.moto
    installed.health.status = 500
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    installed.health.on_ask = lambda: moto.deny("lambda:UpdateAlias")
    terminal.send("yes")
    done = terminal.finish()
    installed.health.on_ask = None
    installed.health.status = 200
    moto.allow("lambda:UpdateAlias")
    out = done.output.replace("\r", "")
    assert done.code == 1, out[-3000:]
    assert "could not be moved back" in out
    assert f"I couldn't move {LIFECYCLE} back to version {installed.old[LIFECYCLE]}" in out
    assert (
        f"aws lambda update-alias --function-name {LIFECYCLE} --name live --function-version "
        f"{installed.old[LIFECYCLE]}"
    ) in out
    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))

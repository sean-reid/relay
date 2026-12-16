"""`update` killed between the alias move and its check, then run again."""

import json

import pytest
from update_support import (
    ARGS,
    ORDER,
    TOKEN,
    Installed,
    live,
    settled,
    update,
)

from stand_in_world import Terminal

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_a_function_killed_between_its_alias_move_and_its_check_is_found_and_the_rest_still_moves(
    installed: Installed,
) -> None:
    moto = installed.moto
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    moto.hold("lambda:Invoke")
    terminal.send("yes")
    moto.wait_held("lambda:Invoke", reading=terminal)
    terminal.process.kill()
    killed = terminal.finish()
    moto.release("lambda:Invoke", abandon=True)
    assert live(moto)[TOKEN]["version"] != installed.old[TOKEN], killed.output[-2500:]
    assert live(moto)[TOKEN]["sha"] == installed.new[TOKEN]
    moto.set_answer(TOKEN, json.dumps({"refused": "internal_error"}))
    try:
        done = update(installed)
        assert done.code == 1, done.output[-3000:]
        out = done.output.replace("\r", "")
        settled(installed, dict.fromkeys(ORDER, True))
        assert "The token function runs this commit but fails its check" in out
        assert f"Its logs are in /aws/lambda/{TOKEN}." in out
        assert "aws lambda update-alias" not in out
        assert "--allow-older" in out
        again = update(installed)
        assert again.code == 1, again.output[-3000:]
        assert "Nothing to change" not in again.output
        assert "The token function runs this commit but fails its check" in again.output
    finally:
        moto.set_answer(TOKEN, None)
    fixed = update(installed)
    assert fixed.code == 0, fixed.output[-3000:]
    assert "Nothing to change" in fixed.output

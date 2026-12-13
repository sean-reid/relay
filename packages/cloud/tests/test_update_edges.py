"""An error around the API, and a check that cannot be asked. The other cases are in
test_update_edges_mixed.py."""

import pytest
from update_support import (
    ARGS,
    TOKEN,
    Installed,
    live,
    update,
)

from stand_in_world import Terminal

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_an_error_around_the_api_that_is_not_its_check_says_where_it_and_the_release_stand(
    installed: Installed,
) -> None:
    moto = installed.moto
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    installed.health.on_ask = lambda: moto.deny("lambda:GetAlias")
    terminal.send("yes")
    done = terminal.finish()
    installed.health.on_ask = None
    moto.allow("lambda:GetAlias")
    out = done.output.replace("\r", "")
    assert done.code == 1, out[-3000:]
    assert "I couldn't read which version of relay-api its live alias serves" in out
    assert "I couldn't read which version the API's alias serves now." in out
    assert f"The worker's release was left at {installed.head[:12]}." in out
    assert "I couldn't read the install back to check it" in out
    again = update(installed)
    assert again.code == 0, again.output[-3000:]


def test_a_check_that_could_not_be_asked_puts_the_function_back_after_a_move(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.deny("lambda:Invoke")
    moved = update(installed)
    text = moved.output.replace("\r", "")
    assert moved.code == 1, text[-3000:]
    assert "it could not be checked" in text
    assert f"I moved its live alias back to version {installed.old[TOKEN]}." in text
    assert live(moto)[TOKEN]["version"] == installed.old[TOKEN]
    assert "FAILING" not in text

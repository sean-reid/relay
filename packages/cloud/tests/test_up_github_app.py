"""The real command with the GitHub App step, from an empty account, against the AWS stand-in and a
fake GitHub on loopback. The tests play the owner's browser over HTTP and answer on a pseudo-terminal."""

import pytest
from app_github import FakeGitHub
from app_step import ARGS, ID, KEY, LIST, interrupt, make_new_app, owner_box, parameter
from browser_stand_in import Browser

from aws_sandbox import Sandbox
from stand_in_world import Moto, Terminal

pytestmark = pytest.mark.tofu


def test_a_fresh_install_makes_the_app_and_a_second_run_leaves_it_alone(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, box = world
    box = owner_box(box, github, None)
    browser = Browser(github.url)
    terminal = Terminal(box, ARGS)
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output
    assert "GitHub App: after the install, I open your browser so you can make the App" in screen
    terminal.send("yes")
    app = make_new_app(terminal, github, browser, ["owner/one", "owner/two"], "owner/one")
    first = terminal.finish()
    browser.join()
    assert first.code == 0, first.output[-3000:]
    assert (
        "GitHub App: 'relay-e2e' is set up. relay can open pull requests in owner/one."
        in first.output
    )
    assert "Not set up yet" not in first.output
    assert parameter(moto, ID) == str(app.app_id)
    assert parameter(moto, KEY) == app.pem
    assert parameter(moto, LIST) == "owner/one"
    for secret in (app.pem, app.client_secret, app.webhook_secret):
        assert secret not in first.output
    print(first.output)

    again = Terminal(box, ARGS)
    second = again.finish()
    assert second.code == 0, second.output[-2000:]
    assert "Nothing to change" in second.output
    assert "The GitHub App 'relay-e2e' is already set up, so I left it alone." in second.output
    assert "Which one" not in second.output
    assert "Allow which?" not in second.output
    assert "Installed but not in relay's list, so not used: owner/two." in second.output
    assert parameter(moto, KEY) == app.pem
    assert github.conversions == 1


def test_a_stop_in_the_middle_of_the_app_step_is_finished_by_the_next_run(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, box = world
    box = owner_box(box, github, None)
    browser = Browser(github.url)
    first = Terminal(box, ARGS)
    first.wait_for("Type yes to go ahead")
    first.send("yes")
    first.wait_for("Which one [1]: ")
    first.send("")
    first.wait_for("belong to your own account")
    first.send("account")
    first.wait_for("Name for the App")
    first.send("relay-stopped")
    first.wait_for("on this computer.")
    interrupt(first)
    stopped = first.finish()
    assert stopped.code == 130, stopped.output[-3000:]
    assert (
        "If you clicked Create GitHub App on GitHub, the App exists but relay has no key"
        in stopped.output
    )
    assert "Nothing was made" not in stopped.output
    assert "Dashboard: https://" in stopped.output
    assert "Sign in as owner@example.com" in stopped.output
    assert "GitHub App: stopped before it finished." in stopped.output
    assert (
        "I skipped the wait for the worker's first beat, because you stopped me." in stopped.output
    )
    assert "Worker: " in stopped.output
    assert parameter(moto, ID) is None
    assert github.apps == {}

    second = Terminal(box, ARGS)
    second.wait_for("Which one [1]: ")
    app = make_new_app(second, github, browser, ["owner/one"], "all")
    done = second.finish()
    browser.join()
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
    assert parameter(moto, KEY) == app.pem
    assert "GitHub App: 'relay-e2e' is set up." in done.output

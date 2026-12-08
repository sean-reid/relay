"""The real command with the GitHub App step, against the AWS stand-in and a fake GitHub on
loopback. The tests play the owner's browser over HTTP and answer on a pseudo-terminal."""

import dataclasses
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
from app_github import App, FakeGitHub
from browser_stand_in import Browser

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, Terminal, run_without_terminal

pytestmark = pytest.mark.tofu

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
ID = "/relay/secrets/github-app-id"
KEY = "/relay/secrets/github-app-key"
LIST = "/relay/config/broker_repositories"
ADDRESS = re.compile(r"Open (http://127\.0\.0\.1:\d+/) in a browser on this computer")


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    yield fake
    fake.stop()


def owner_box(box: Sandbox, github: FakeGitHub, app: str | None) -> Sandbox:
    """The owner's environment with the fake GitHub, and no way to open a browser."""
    env = {k: v for k, v in box.env.items() if k != "RELAY_TEST_GITHUB_APP"}
    env["RELAY_TEST_APP_GITHUB"] = github.url
    env["SSH_CONNECTION"] = "10.0.0.1 22 10.0.0.2 22"
    if app is not None:
        env["RELAY_TEST_GITHUB_APP"] = app
    return dataclasses.replace(box, env=env)


def parameter(moto: Moto, name: str) -> str | None:
    try:
        return str(
            moto.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        )
    except Exception:
        return None


def make_new_app(
    terminal: Terminal, github: FakeGitHub, browser: Browser, repos: list[str], allow: str | None
) -> App:
    """Answers the questions of a new App, plays the browser, and installs the App."""
    terminal.wait_for("Which one [1]: ")
    terminal.send("")
    terminal.wait_for("belong to your own account")
    terminal.send("account")
    terminal.wait_for("Name for the App")
    terminal.send("relay-e2e")
    terminal.wait_for("I couldn't open a browser.")
    terminal.wait_for("on this computer.")
    address = ADDRESS.search(terminal.output)
    assert address is not None
    browser.start(address.group(1))
    terminal.wait_for("Press Ctrl-C to skip the wait.")
    app = next(iter(github.apps.values()))
    github.install(app, "owner", repos)
    if allow is not None:
        terminal.wait_for("Allow which?")
        terminal.send(allow)
    return app


def interrupt(terminal: Terminal) -> None:
    os.write(terminal.master, b"\x03")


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


def test_a_fresh_install_that_finds_only_the_apps_pair_reuses_it(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, box = world
    app = github.make_app("kept-app")
    github.install(app, "owner", ["owner/one"])
    ssm = moto.client("ssm")
    ssm.put_parameter(Name=ID, Value=str(app.app_id), Type="SecureString")
    ssm.put_parameter(Name=KEY, Value=app.pem, Type="SecureString")
    terminal = Terminal(owner_box(box, github, None), [*ARGS, "--github-allow", "all"])
    terminal.wait_for("Type yes to go ahead")
    assert "GitHub App: its id and key are already stored." in terminal.output
    terminal.send("yes")
    result = terminal.finish()
    assert result.code == 0, result.output[-3000:]
    assert "I won't touch it" not in result.output
    assert "The GitHub App 'kept-app' is already set up, so I left it alone." in result.output
    assert github.conversions == 0
    assert parameter(moto, KEY) == app.pem
    assert parameter(moto, LIST) == "owner/one"


def test_skipping_the_app_does_not_fail_up_and_an_existing_app_can_be_added_later(
    world: tuple[Moto, Sandbox], github: FakeGitHub, tmp_path: Path
) -> None:
    moto, box = world
    skipped = Terminal(owner_box(box, github, "skip"), ARGS)
    skipped.wait_for("Type yes to go ahead")
    assert "GitHub App: skipped, as you asked." in skipped.output
    skipped.send("yes")
    first = skipped.finish()
    assert first.code == 0, first.output[-3000:]
    assert "Skipped the GitHub App." in first.output
    assert (
        "GitHub App: not set up, so relay can't open pull requests by itself. "
        "Run `uv run relay-cloud up` again to set it up."
    ) in first.output
    assert parameter(moto, ID) is None
    quiet = run_without_terminal(owner_box(box, github, None), ARGS)
    assert quiet.code == 0, quiet.output[-2000:]
    assert "There is no terminal to ask in, so I am skipping the GitHub App." in quiet.output
    assert "GitHub App: not set up, so relay can't open pull requests by itself." in quiet.output
    app = github.make_app("mine")
    github.install(app, "owner", ["owner/one", "owner/two"])
    pem = tmp_path / "app.pem"
    pem.write_text(app.pem)
    pem.chmod(stat.S_IRUSR | stat.S_IWUSR)
    later = Terminal(
        owner_box(box, github, None),
        [
            *ARGS,
            "--github-app",
            "existing",
            "--github-app-id",
            str(app.app_id),
            "--github-app-key-file",
            str(pem),
            "--github-allow",
            "owner/two",
        ],
    )
    second = later.finish()
    assert second.code == 0, second.output[-3000:]
    assert "Nothing to change" in second.output
    assert (
        "GitHub App: 'mine' is set up. relay can open pull requests in owner/two." in second.output
    )
    assert parameter(moto, ID) == str(app.app_id)
    assert parameter(moto, KEY) == app.pem
    assert parameter(moto, LIST) == "owner/two"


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

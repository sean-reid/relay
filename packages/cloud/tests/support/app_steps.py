"""The answers and the browser of a new GitHub App, played the way the owner would."""

import re

from app_github import App, FakeGitHub
from browser_stand_in import Browser

from stand_in_world import Terminal

ADDRESS = re.compile(r"Open (http://127\.0\.0\.1:\d+/) in a browser on this computer")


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

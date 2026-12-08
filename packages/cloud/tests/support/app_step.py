"""The GitHub App step against a fake GitHub: the owner's environment and the answers to its questions."""

import dataclasses
import os
import re

from app_github import App, FakeGitHub
from browser_stand_in import Browser

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, Terminal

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

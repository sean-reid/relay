"""relay's GitHub App: made from a manifest in a few clicks, or an App the owner already has.

`set_up` is what `up` calls. It looks at what is stored first, so running it again leaves a working
App alone, and it never replaces a working key without a yes. The private key goes from GitHub's
reply into Parameter Store and nowhere else.
"""

import os
import re
import secrets
import time
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from relay_cloud import github_params, prompts
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_callback import Callback
from relay_cloud.github_calls import (
    AppInfo,
    AppKey,
    AsApp,
    Created,
    Installation,
    KeyRejectedError,
    exchange,
)
from relay_cloud.github_host import GitHubHost
from relay_cloud.github_manifest import MAX_NAME
from relay_cloud.github_params import StoreFailedError
from relay_cloud.prompts import say, warn
from relay_publish.appconfig import app_jwt, read_key
from relay_publish.publish import PublishError

AGAIN = "relay-cloud up"
NAME = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9 -]{{0,{MAX_NAME - 1}}}$")
ORGANIZATION = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
APP_ID = re.compile(r"^[0-9]{1,12}$")
CHOICE = re.compile(r"^(1|2|3|new|existing|skip)$")
KINDS = {
    "1": "new",
    "new": "new",
    "2": "existing",
    "existing": "existing",
    "3": "skip",
    "skip": "skip",
}
SSH_VARIABLES = ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")

Status = Literal["ready", "not_installed", "skipped", "key_rejected", "key_lost"]


@dataclass(frozen=True)
class Request:
    """What the command line already answered. None means ask."""

    choice: str | None = None
    organization: str | None = None
    personal: bool = False
    name: str | None = None
    app_id: str | None = None
    key_file: Path | None = None
    replace: bool = False
    wanted: tuple[str, ...] = ()


@dataclass(frozen=True)
class Outcome:
    status: Status
    name: str = ""
    accounts: tuple[str, ...] = ()
    repositories: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    changed: bool = False


@dataclass
class Tools:
    """What the flow talks through. The defaults are real; a test replaces them."""

    host: GitHubHost = field(default_factory=GitHubHost)
    read: Callable[[str], str] = input
    opener: Callable[[str], bool] | None = None
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    callback_seconds: float = 900
    install_seconds: float = 600
    poll_seconds: float = 3
    sleep: Callable[[float], None] | None = None
    monotonic: Callable[[], float] | None = None

    def open(self, url: str) -> bool:
        if self.opener is not None:
            return self.opener(url)
        if any(self.environ.get(name) for name in SSH_VARIABLES):
            return False
        try:
            return bool(webbrowser.open(url))
        except webbrowser.Error:
            return False


def set_up(ssm: Any, request: Request | None = None, tools: Tools | None = None) -> Outcome:
    """Sets the App up, or recognises it. A refusal that needs the owner is a CloudError."""
    request = request or Request()
    tools = tools or Tools()
    stored, anything = github_params.read(ssm)
    if stored is not None:
        found = _look(stored, tools)
        if found is not None and not request.replace:
            say(f"The GitHub App '{found}' is already set up, so I left it alone.")
            return _installed(stored, request, tools, changed=False)
        if found is None and not _replace_broken(request, tools):
            return Outcome("key_rejected")
    elif anything:
        say("Only half of the GitHub App's details are stored, so relay can't use them.")
        if not _replace_broken(request, tools):
            return Outcome("key_rejected")
    choice = _choice(request, tools)
    if choice == "skip":
        say(
            "Skipped the GitHub App. relay can't open pull requests until it is set up. "
            f"Run {AGAIN} again whenever you want to."
        )
        return Outcome("skipped")
    overwrite = anything
    if choice == "existing":
        key, chosen = _existing(request, tools)
        _keep(ssm, key, overwrite)
        say("Saved the App's id and key in your AWS account.")
        name, slug = chosen.name, chosen.slug
    else:
        done = _make(ssm, request, tools, overwrite)
        if isinstance(done, Outcome):
            return done
        key, name, slug = done
    say(f"The GitHub App is '{name}'.")
    return _installed(key, request, tools, changed=True, slug=slug)


def _look(key: AppKey, tools: Tools) -> str | None:
    """The stored App's name when GitHub accepts its key, None when it does not."""
    try:
        return AsApp(tools.host, key).info().name
    except KeyRejectedError:
        return None


def _replace_broken(request: Request, tools: Tools) -> bool:
    say("GitHub no longer accepts the stored App key. relay can't open pull requests with it.")
    if request.replace:
        return True
    if not prompts.interactive():
        say(f"Run {AGAIN} in a terminal to replace it.")
        return False
    answer = tools.read("Replace it with a new App or another one? Type yes to replace it: ")
    if answer.strip() == "yes":
        return True
    say("I left it as it is.")
    return False


def _choice(request: Request, tools: Tools) -> str:
    if request.choice is not None:
        return KINDS[request.choice]
    if not prompts.interactive():
        return "skip"
    say("")
    say("relay opens pull requests as a GitHub App that you own.")
    say("  1  Make a new App. It takes a few clicks.")
    say("  2  Use an App I already have.")
    say("  3  Skip this for now.")
    answer = prompts.ask(
        "Which one",
        "--github-app",
        CHOICE,
        "type 1, 2 or 3",
        given=None,
        default="1",
        read=tools.read,
    )
    return KINDS[answer]


def _organization(request: Request, tools: Tools) -> str | None:
    if request.organization is not None:
        return request.organization
    if request.personal:
        return None
    where = prompts.ask(
        "Should the App belong to your own account, or to an organization? (account/organization)",
        "--github-organization",
        re.compile(r"^(account|organization)$"),
        "type account or organization",
        given=None,
        default="account",
        read=tools.read,
    )
    if where == "account":
        return None
    return prompts.ask(
        "Organization name, as in github.com/NAME",
        "--github-organization",
        ORGANIZATION,
        "letters, digits and hyphens",
        given=None,
        read=tools.read,
    )


def _name(request: Request, tools: Tools) -> str:
    say("App names are unique across GitHub, and can be up to 34 characters.")
    return prompts.ask(
        "Name for the App",
        "--github-app-name",
        NAME,
        f"letters, digits, spaces and hyphens, at most {MAX_NAME}",
        given=request.name,
        default=f"relay-{secrets.token_hex(3)}",
        read=tools.read,
    )


def _make(
    ssm: Any, request: Request, tools: Tools, overwrite: bool
) -> tuple[AppKey, str, str] | Outcome:
    organization = _organization(request, tools)
    page = Callback(tools.host.web, _name(request, tools), organization)
    created: Created | None = None
    try:
        say("")
        say("I'm opening a page in your browser. Click the button on it, then click")
        say('"Create GitHub App" on GitHub. If GitHub says the name is taken, type another')
        say("name there and I'll use the one you pick.")
        if tools.open(page.address):
            say(f"If the page didn't open, open {page.address} in your browser.")
        else:
            say(f"I couldn't open a browser. Open {page.address} in a browser on this computer.")
            say(
                "Over SSH, forward the port first (ssh -L "
                f"{page.port}:127.0.0.1:{page.port} ...) and open it on your own computer."
            )
        limit = _span(tools.callback_seconds)
        say(f"Waiting up to {limit} for you. Ctrl-C stops me.")
        code = page.wait(tools.callback_seconds)
        if code is None:
            raise CloudError(
                f"GitHub didn't send you back within {limit}, so I stopped. "
                f"Nothing was made. Run {AGAIN} again."
            )
        created = exchange(tools.host, code)
        del code
        try:
            github_params.store(ssm, created.key, overwrite=overwrite)
        except StoreFailedError as error:
            _lost(tools, created, organization, str(error))
            return Outcome("key_lost", created.name)
    except (KeyboardInterrupt, Terminated):
        if created is not None:
            _lost(tools, created, organization, "I was stopped before I saved it.")
        elif page.arrived:
            warn(_maybe_made(tools, organization))
        else:
            warn(f"Stopped. Nothing was made. Run {AGAIN} again when you're ready.")
        raise
    finally:
        page.close()
    say("Saved the App's id and private key in your AWS account.")
    return created.key, created.name, created.slug


def _span(seconds: float) -> str:
    return f"{int(seconds // 60)} minutes" if seconds >= 120 else f"{int(seconds)} seconds"


def _settings(tools: Tools, organization: str | None, slug: str = "") -> str:
    base = f"{tools.host.web}/organizations/{organization}" if organization else tools.host.web
    return f"{base}/settings/apps" + (f"/{slug}" if slug else "")


def _lost(tools: Tools, created: Created, organization: str | None, why: str) -> None:
    warn(
        f"The App '{created.name}' exists on GitHub, but relay has no key for it. {why} "
        "GitHub shows a key only once."
    )
    warn(
        f"Open {_settings(tools, organization, created.slug)} to delete the App or make "
        f"a new private key. Then run {AGAIN} again and choose 'Use an App I already have'."
    )


def _maybe_made(tools: Tools, organization: str | None) -> str:
    return (
        "Stopped after GitHub sent you back. The App may exist without a key stored. "
        f"Look at {_settings(tools, organization)}, delete it there if it is there, "
        f"and run {AGAIN} again."
    )


def _existing(request: Request, tools: Tools) -> tuple[AppKey, AppInfo]:
    app_id = prompts.ask(
        "The App's ID, from its settings page on GitHub",
        "--github-app-id",
        APP_ID,
        "digits only",
        given=request.app_id,
        read=tools.read,
    )
    if request.key_file is not None:
        path = request.key_file
    else:
        if not prompts.interactive():
            raise CloudError("I need --github-app-key-file, or run me in a terminal.")
        path = Path(tools.read("Path to the App's private key file (.pem): ").strip()).expanduser()
    try:
        pem = read_key(path)
        app_jwt(app_id, pem)
    except PublishError as error:
        raise CloudError(f"I can't use that key file: {error}") from None
    key = AppKey(app_id, pem)
    try:
        found = AsApp(tools.host, key).info()
    except KeyRejectedError:
        raise CloudError(
            "GitHub did not accept that id and key together. I stored nothing."
        ) from None
    return key, found


def _keep(ssm: Any, key: AppKey, overwrite: bool) -> None:
    try:
        github_params.store(ssm, key, overwrite=overwrite)
    except StoreFailedError as error:
        raise CloudError(f"{error} I stored nothing. Run {AGAIN} again.") from None


def _installed(
    key: AppKey, request: Request, tools: Tools, *, changed: bool, slug: str | None = None
) -> Outcome:
    client = AsApp(tools.host, key)
    info = client.info()
    slug = slug or info.slug
    present = _live(client.installations())
    if not present:
        present = _wait_for_install(client, tools, slug)
    if not present:
        return Outcome("not_installed", info.name, changed=changed)
    repositories: list[str] = []
    for item in present:
        repositories.extend(client.repositories(item.installation_id))
    accounts = tuple(item.account for item in present)
    missing = tuple(name for name in request.wanted if name not in repositories)
    say(f"relay can now open pull requests as '{info.name}' on {', '.join(accounts)}.")
    say(
        "Repositories it can use: " + ", ".join(repositories)
        if repositories
        else "No repository is selected yet. Add some on the App's installation page."
    )
    if missing:
        say(f"Not included yet: {', '.join(missing)}. Add them on the installation page.")
    return Outcome("ready", info.name, accounts, tuple(repositories), missing, changed)


def _live(items: list[Installation]) -> list[Installation]:
    return [item for item in items if not item.suspended]


def _wait_for_install(client: AsApp, tools: Tools, slug: str) -> list[Installation]:
    sleep = tools.sleep or time.sleep
    clock = tools.monotonic or time.monotonic
    url = f"{tools.host.web}/apps/{slug}/installations/new"
    say("")
    say("Now install the App on the repositories relay should work in.")
    say("Choose them on GitHub's page, then click Install.")
    if not tools.open(url):
        say(f"Open this address in a browser: {url}")
    say(f"Waiting up to {_span(tools.install_seconds)}. Press Ctrl-C to skip the wait.")
    say(f"You can install it later at {url} and run {AGAIN} again.")
    deadline = clock() + tools.install_seconds
    try:
        while clock() < deadline:
            found = _live(client.installations())
            if found:
                return found
            sleep(tools.poll_seconds)
    except KeyboardInterrupt:
        say("Skipped the wait.")
        return []
    say("Nobody installed it in that time. Install it later at the address above.")
    return []

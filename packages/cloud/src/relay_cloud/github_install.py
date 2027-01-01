"""After the key is stored: the installation, what it may do, and which repositories relay may use."""

import time
from typing import Any

from relay_cloud import github_list
from relay_cloud.github_calls import PAGE_SIZE, PAGES, AppKey, AsApp, Installation
from relay_cloud.github_types import Outcome, Request, Tools, again
from relay_cloud.prompts import say

WRITE = ("write", "admin")


def span(seconds: float) -> str:
    return f"{int(seconds // 60)} minutes" if seconds >= 120 else f"{int(seconds)} seconds"


def live(items: list[Installation]) -> list[Installation]:
    return [item for item in items if not item.suspended]


def can_publish(item: Installation) -> bool:
    return all(item.permissions.get(name) in WRITE for name in ("contents", "pull_requests"))


def client_for(key: AppKey, tools: Tools) -> AsApp:
    return AsApp(tools.host, key, tools.sleep or time.sleep, tools.wall or time.time)


def finish(
    ssm: Any, key: AppKey, request: Request, tools: Tools, *, changed: bool, slug: str | None = None
) -> Outcome:
    client = client_for(key, tools)
    info = client.info()
    every = client.installations()
    present = live(every)
    for item in every:
        if item.suspended:
            say(
                f"The App's installation on {item.account} is suspended. Unsuspend it at {item.address}."
            )
    if not present:
        present = _wait(client, tools, slug or info.slug)
    if not present:
        return Outcome("not_installed", info.name, changed=changed)
    good = [item for item in present if can_publish(item)]
    for item in present:
        if item not in good:
            say(
                f"The App's installation on {item.account} does not give it Contents and Pull "
                f"requests write access, so relay can't open pull requests there. Open "
                f"{item.address} and accept the permissions it asks for."
            )
    if not good:
        return Outcome("permissions_missing", info.name, changed=changed)
    installed: list[str] = []
    unlisted_from = 0
    for item in good:
        names, cut = client.repositories(item.installation_id)
        if cut:
            unlisted_from = PAGES * PAGE_SIZE
            say(
                f"The App is installed on more than {PAGES * PAGE_SIZE} repositories on "
                f"{item.account}. I listed only the first {PAGES * PAGE_SIZE}."
            )
        installed.extend(name for name in names if name not in installed)
    accounts = tuple(item.account for item in good)
    return _listed(
        ssm,
        request,
        tools,
        info.name,
        accounts,
        installed,
        changed,
        everything=any(item.selection == "all" for item in good),
        install_at=f"{tools.host.web}/apps/{slug or info.slug}/installations/new",
        unlisted_from=unlisted_from,
    )


def _listed(
    ssm: Any,
    request: Request,
    tools: Tools,
    name: str,
    accounts: tuple[str, ...],
    installed: list[str],
    changed: bool,
    *,
    everything: bool,
    install_at: str,
    unlisted_from: int,
) -> Outcome:
    listed = github_list.read(ssm)
    if listed is None:
        say(
            "relay's list of allowed repositories does not exist yet, because the worker is not "
            f"set up. Set the worker up, then run `{again()}` again to choose the repositories."
        )
        return Outcome("not_listed", name, accounts, (), tuple(installed), changed=changed)
    candidates = [repo for repo in installed if repo not in listed.entries]
    nothing_usable = len(candidates) == len(installed)
    picked: list[str] = []
    if request.allow is not None and request.allow.strip() not in ("all", "none"):
        picked = github_list.named(
            request.allow, installed, listed.entries, install_at, unlisted_from
        )
    elif candidates and (changed or request.allow is not None or nothing_usable):
        picked = github_list.choose(candidates, request, tools, everything=everything)
    if picked:
        listed = github_list.add(ssm, listed, picked)
        say(f"Added to relay's list: {', '.join(picked)}.")
    usable = tuple(repo for repo in installed if repo in listed.entries)
    unlisted = tuple(repo for repo in installed if repo not in listed.entries)
    missing = tuple(repo for repo in request.wanted if repo not in usable)
    if usable:
        say(f"relay can open pull requests as '{name}' in: {', '.join(usable)}.")
    else:
        say(
            "relay can't open pull requests anywhere yet: none of the repositories the App is "
            f"installed on are in relay's list. Run `{again()}` again to add them."
        )
    if unlisted and usable:
        say(
            f"Installed but not in relay's list, so not used: {', '.join(unlisted)}. "
            f"To allow one, run `{again()} --github-allow OWNER/NAME`."
        )
    if missing:
        say(f"Not usable yet: {', '.join(missing)}.")
    return Outcome(
        "ready" if usable else "not_listed", name, accounts, usable, unlisted, missing, changed
    )


def _wait(client: AsApp, tools: Tools, slug: str) -> list[Installation]:
    sleep = tools.sleep or time.sleep
    clock = tools.monotonic or time.monotonic
    url = f"{tools.host.web}/apps/{slug}/installations/new"
    say("")
    say("Now install the App on the repositories relay should work in.")
    say("Choose them on GitHub's page, then click Install.")
    if not tools.open(url):
        say(f"Open this address in a browser: {url}")
    say(f"Waiting up to {span(tools.install_seconds)}. Press Ctrl-C to skip the wait.")
    say(f"You can install it later at {url} and run `{again()}` again.")
    deadline = clock() + tools.install_seconds
    try:
        while clock() < deadline:
            found = live(client.installations())
            if found:
                return found
            sleep(tools.poll_seconds)
    except KeyboardInterrupt:
        say("Skipped the wait.")
        return []
    say("Nobody installed it in that time. Install it later at the address above.")
    return []

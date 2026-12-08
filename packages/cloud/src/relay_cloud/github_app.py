"""relay's GitHub App: made from a manifest in a few clicks, or an App the owner already has.

`set_up` is what `up` calls. It looks at what is stored first, so running it again leaves a working
App alone, and it never replaces a working key without a yes. The private key goes from GitHub's
reply into Parameter Store and nowhere else.
"""

import re
import secrets
import time
from pathlib import Path
from typing import Any

from relay_cloud import github_params, prompts, signals
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_callback import Callback
from relay_cloud.github_calls import (
    AppInfo,
    AppKey,
    Created,
    KeyRejectedError,
    KeyUnusableError,
    MaybeMadeError,
    UnavailableError,
    clock_offset,
    exchange,
    skewed,
)
from relay_cloud.github_install import client_for, finish, span
from relay_cloud.github_manifest import MAX_NAME
from relay_cloud.github_params import Stored, StoreFailedError
from relay_cloud.github_types import Outcome, Request, Tools, again
from relay_cloud.prompts import say, warn
from relay_publish.appconfig import app_jwt, read_key
from relay_publish.publish import PublishError

__all__ = ["Outcome", "Request", "Tools", "set_up"]

NAME = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9 -]{{0,{MAX_NAME - 1}}}$")
ORGANIZATION = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
APP_ID = re.compile(r"^[0-9]{1,12}$")
NEW_APP_ATTEMPTS = 6
NEW_APP_PAUSE = 1.5
CHOICE = re.compile(r"^(1|2|3|new|existing|skip)$")
KINDS = {
    "1": "new",
    "new": "new",
    "2": "existing",
    "existing": "existing",
    "3": "skip",
    "skip": "skip",
}


def set_up(ssm: Any, request: Request | None = None, tools: Tools | None = None) -> Outcome:
    """Sets the App up, or recognises it. A refusal that needs the owner is a CloudError."""
    request = _validated(request or Request())
    tools = tools or Tools()
    stored = github_params.read(ssm)
    keep_old = False
    if stored.key is not None:
        kind, looked = _look(stored.key, tools)
        if isinstance(looked, Outcome):
            return looked
        if kind == "works":
            if not request.replace:
                say(f"The GitHub App '{looked}' is already set up, so I left it alone.")
                return _finish(ssm, stored.key, request, tools, changed=False)
            keep_old = True
        else:
            reason = (
                "The stored key is not an unencrypted RSA private key."
                if kind == "unusable"
                else "GitHub does not accept the stored key."
            )
            if not _replace(request, tools, reason):
                return Outcome("key_rejected")
    elif stored.anything:
        have = "the id" if stored.app_id is not None else "the key"
        say(f"Only half of the GitHub App's details are stored ({have}), so relay can't use them.")
        if not _replace(request, tools, ""):
            return Outcome("key_rejected")
    choice = _choice(request, tools)
    if choice == "skip":
        say(
            "Skipped the GitHub App. relay can't open pull requests until it is set up. "
            f"Run `{again()}` again whenever you want to."
        )
        return Outcome("skipped")
    if choice == "existing":
        key, chosen = _existing(request, tools)
        refused = _save(ssm, key, stored, tools, None, None, keep_old)
        if refused is not None:
            return refused
        name, slug = chosen.name, chosen.slug
    else:
        done = _make(ssm, request, tools, stored, keep_old)
        if isinstance(done, Outcome):
            return done
        key, name, slug = done
    say(f"The GitHub App is '{name}'.")
    return _finish(ssm, key, request, tools, changed=True, slug=slug)


def _finish(
    ssm: Any, key: AppKey, request: Request, tools: Tools, *, changed: bool, slug: str | None = None
) -> Outcome:
    """The rest of the step, which runs with the App's id and key already in Parameter Store."""
    try:
        return finish(ssm, key, request, tools, changed=changed, slug=slug)
    except CloudError as error:
        raise CloudError(
            f"The App's id and key are saved. {error} Run `{again()}` again to finish."
        ) from None
    except (KeyboardInterrupt, Terminated):
        warn(f"Stopped. The App's id and key are saved. Run `{again()}` again to finish.")
        raise


def _validated(request: Request) -> Request:
    checks = (
        ("--github-app", request.choice, CHOICE, "1, 2, 3, new, existing or skip"),
        ("--github-organization", request.organization, ORGANIZATION, "an organization name"),
        (
            "--github-app-name",
            request.name,
            NAME,
            f"letters, digits, spaces, hyphens, up to {MAX_NAME}",
        ),
        ("--github-app-id", request.app_id, APP_ID, "digits only"),
    )
    for flag, value, pattern, problem in checks:
        if value is not None and not pattern.match(value):
            raise CloudError(f"{flag} {value!r} is not valid: {problem}.")
    if request.organization is not None and request.personal:
        raise CloudError("The App can belong to your account or to an organization, not both.")
    return request


def _skew_outcome(tools: Tools, saved: bool = False) -> Outcome | None:
    offset = clock_offset(tools.host, tools.wall or time.time)
    if not skewed(offset):
        return None
    assert offset is not None
    say(
        f"GitHub refused the App's key, and this computer's clock is {abs(offset) / 60:.0f} "
        f"minutes {'ahead of' if offset > 0 else 'behind'} GitHub's. A wrong clock makes GitHub "
        f"refuse a good key. Fix the clock and run `{again()}` again. "
        + ("The details are saved." if saved else "I changed nothing.")
    )
    return Outcome("clock_skewed")


def _look(key: AppKey, tools: Tools) -> tuple[str, str | Outcome | None]:
    """Whether GitHub accepts the stored key: ("works", name), ("rejected", None) or
    ("unusable", None) for a key that is no RSA key, or ("stop", outcome) when nothing can be
    said because GitHub is down or this clock is wrong."""
    try:
        return "works", client_for(key, tools).info().name
    except KeyUnusableError:
        return "unusable", None
    except KeyRejectedError:
        skew = _skew_outcome(tools)
        return ("stop", skew) if skew is not None else ("rejected", None)
    except UnavailableError as error:
        say(
            f"I couldn't check the stored GitHub App: {error} I changed nothing. Run me again later."
        )
        return "stop", Outcome("unchecked")


def _replace(request: Request, tools: Tools, reason: str) -> bool:
    if reason:
        say(f"{reason} relay can't open pull requests with it.")
    if request.replace:
        return True
    if not prompts.interactive():
        say(f"Run `{again()}` in a terminal to replace it.")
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
        say("There is no terminal to ask in, so I am skipping the GitHub App.")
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


def _settings(tools: Tools, organization: str | None, slug: str = "") -> str:
    base = f"{tools.host.web}/organizations/{organization}" if organization else tools.host.web
    return f"{base}/settings/apps" + (f"/{slug}" if slug else "")


def _may_exist(tools: Tools, organization: str | None, how: str) -> str:
    return (
        f"{how} If you clicked Create GitHub App on GitHub, the App exists but relay has no key "
        f"for it. Open {_settings(tools, organization)} and delete it there. "
        f"Then run `{again()}` again."
    )


def _make(
    ssm: Any, request: Request, tools: Tools, before: Stored, keep_old: bool
) -> tuple[AppKey, str, str] | Outcome:
    organization = _organization(request, tools)
    page = Callback(
        tools.host.web, _name(request, tools), organization, _settings(tools, organization)
    )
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
        limit = span(tools.callback_seconds)
        say(f"Waiting up to {limit} for you. Ctrl-C stops me.")
        code = page.wait(tools.callback_seconds)
        if code is None:
            raise CloudError(_may_exist(tools, organization, f"I stopped waiting after {limit}."))
        try:
            created = exchange(tools.host, code, tools.sleep or time.sleep)
        except MaybeMadeError as error:
            raise CloudError(
                _may_exist(tools, organization, f"{error}, so I don't know if GitHub made it.")
            ) from None
        del code
        refused = _save(ssm, created.key, before, tools, created, organization, keep_old)
        if refused is not None:
            return refused
    except (KeyboardInterrupt, Terminated) as stop:
        if not getattr(stop, "reported", False):
            if created is not None:
                _lost(tools, created, organization, "I was stopped before I could save it.")
            else:
                warn(_may_exist(tools, organization, "Stopped."))
        raise
    finally:
        page.close()
    if page.extra:
        warn(
            f"GitHub made {page.extra} more App{'s' if page.extra > 1 else ''} from the same page "
            f"that relay did not keep. Delete them at {_settings(tools, organization)}."
        )
    return created.key, created.name, created.slug


def _lost(tools: Tools, created: Created, organization: str | None, why: str) -> None:
    warn(
        f"The App '{created.name}' exists on GitHub, but relay has no key for it. {why} "
        "GitHub shows a key only once."
    )
    warn(
        f"Open {_settings(tools, organization, created.slug)} to delete the App or make "
        f"a new private key. Then run `{again()}` again and choose 'Use an App I already have'."
    )


def _confirmed(key: AppKey, tools: Tools, patient: bool) -> CloudError | None:
    """None when GitHub accepts the pair. A new App can take a moment to be visible, so with
    `patient` a 401 or 404 is asked again for a few seconds."""
    sleep = tools.sleep or time.sleep
    for attempt in range(NEW_APP_ATTEMPTS if patient else 1):
        try:
            client_for(key, tools).info()
            return None
        except (KeyRejectedError, KeyUnusableError) as error:
            last: CloudError = error
        except UnavailableError as error:
            last = error
            if error.status != 404:
                return last
        if attempt + 1 < NEW_APP_ATTEMPTS and patient:
            sleep(NEW_APP_PAUSE)
    return last


def _save(
    ssm: Any,
    key: AppKey,
    before: Stored,
    tools: Tools,
    created: Created | None,
    organization: str | None,
    keep_old: bool,
) -> Outcome | None:
    """Checks the pair with GitHub, then writes it as a pair that no signal cuts in two, and
    reads it back. None means it is stored. A new App's key is saved even when GitHub has not
    accepted it yet, since GitHub shows it only once, unless a working pair is stored."""
    wrote = False
    try:
        problem = None if created is None else _confirmed(key, tools, True)
        if problem is not None and keep_old:
            assert created is not None
            warn(
                f"GitHub does not accept the new App's key ({problem}) so I kept the App you "
                f"had, unchanged. The new App '{created.name}' exists on GitHub and relay did "
                f"not keep its key. Open {_settings(tools, organization, created.slug)} to "
                f"delete it. Then run `{again()}` again."
            )
            return Outcome("unchecked" if isinstance(problem, UnavailableError) else "key_rejected")
        hold = signals.Held()
        failure: StoreFailedError | None = None
        with hold:
            try:
                github_params.store(ssm, key, before)
                wrote = True
            except StoreFailedError as error:
                failure = error
        if failure is not None:
            state = (
                "Nothing in Parameter Store changed."
                if not failure.left
                else f"I could not put back {', '.join(failure.left)}, which now hold the new "
                "App's values, so the stored pair is mixed and relay can't use it."
            )
            said = f"{failure} {state}"
            if created is None:
                warn(f"{said} Run `{again()}` again.")
                hold.reraise()
                raise CloudError(f"{said} Run `{again()}` again.")
            _lost(tools, created, organization, said + (" I was stopped." if hold.signum else ""))
            hold.reraise()
            return Outcome("key_lost", created.name)
        say("Saved the App's id and private key in your AWS account.")
        if hold.signum is not None:
            warn(f"Stopped. The App's id and key are saved. Run `{again()}` again to finish.")
            hold.reraise()
        try:
            held = github_params.read(ssm).key
        except CloudError:
            warn(
                "The App's id and key are saved, but I couldn't read them back to check. "
                f"Run `{again()}` again."
            )
            return Outcome("unchecked")
        if held != key:
            warn(
                "I saved the App's details but Parameter Store does not return what I wrote. "
                f"Run `{again()}` again and choose 'Use an App I already have'."
            )
            return Outcome("key_lost", "" if created is None else created.name)
        if problem is not None:
            warn(
                f"The App's id and key are saved, but GitHub has not accepted them yet ({problem}). "
                f"Run `{again()}` again to check."
            )
            return Outcome("unchecked")
        return None
    except (KeyboardInterrupt, Terminated) as stop:
        if not getattr(stop, "reported", False):
            if wrote:
                warn(f"Stopped. The App's id and key are saved. Run `{again()}` again to finish.")
            elif created is not None:
                _lost(tools, created, organization, "I was stopped before I saved anything.")
            else:
                warn("Stopped before anything was saved.")
            stop.__dict__["reported"] = True
        raise


def _existing(request: Request, tools: Tools) -> tuple[AppKey, AppInfo]:
    app_id = prompts.ask(
        "The App's ID, from its settings page on GitHub",
        "--github-app-id",
        APP_ID,
        "digits only",
        given=request.app_id,
        read=tools.read,
    )
    try:
        if request.key_pem is not None:
            pem = request.key_pem
        else:
            if request.key_file is not None:
                path = request.key_file
            elif prompts.interactive():
                path = Path(
                    tools.read("Path to the App's private key file (.pem): ").strip()
                ).expanduser()
            else:
                raise CloudError("I need --github-app-key-file, or run me in a terminal.")
            pem = read_key(path)
        app_jwt(app_id, pem)
    except PublishError as error:
        raise CloudError(f"I can't use that key file: {error}") from None
    key = AppKey(app_id, pem)
    try:
        return key, client_for(key, tools).info()
    except KeyRejectedError:
        if _skew_outcome(tools) is not None:
            raise CloudError("I stored nothing.") from None
        raise CloudError(
            "GitHub did not accept that id and key together. I stored nothing."
        ) from None
    except UnavailableError as error:
        raise CloudError(
            f"I couldn't check the key with GitHub: {error} I stored nothing."
        ) from None

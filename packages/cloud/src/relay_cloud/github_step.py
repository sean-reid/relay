"""The GitHub App's part of `up`: the flags, what the screen says, the step and the closing lines."""

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import github_list, prompts
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_app import (
    APP_ID,
    CHOICE,
    KINDS,
    NAME,
    ORGANIZATION,
    Outcome,
    Request,
    Tools,
    set_up,
)
from relay_cloud.github_host import GitHubHost
from relay_cloud.github_params import ID_PARAMETER, KEY_PARAMETER
from relay_cloud.github_types import again
from relay_cloud.prompts import say, warn
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_publish.appconfig import app_jwt, read_key
from relay_publish.publish import PublishError


@dataclass(frozen=True)
class AppOptions:
    github_app: str | None = None
    github_organization: str | None = None
    github_personal: bool = False
    github_app_name: str | None = None
    github_app_id: str | None = None
    github_app_key_file: Path | None = None
    github_allow: str | None = None
    replace_github_app: bool = False
    key_pem: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Step:
    """How the App step ended: the outcome, the error that stopped it, or the signal."""

    outcome: Outcome | None = None
    error: str | None = None
    stop: BaseException | None = None

    @property
    def failed(self) -> bool:
        """Whether `up` ends with exit 1: an error, or a key that is lost or refused."""
        refused = self.outcome is not None and self.outcome.status in ("key_lost", "key_rejected")
        return self.error is not None or refused


def _bad(flag: str, value: object, problem: str) -> CloudError:
    return CloudError(f"{flag} {value!r} is not valid: {problem}.")


def check(options: AppOptions, *, interactive: bool) -> AppOptions:
    """Refuses a wrong or contradictory flag before `up` does anything, and reads the key file
    once, here. Returns the options with the key in them."""
    chosen = None
    if options.github_app is not None:
        if not CHOICE.match(options.github_app):
            raise _bad("--github-app", options.github_app, "new, existing or skip")
        chosen = KINDS[options.github_app]
    for flag, value, pattern, problem in (
        (
            "--github-organization",
            options.github_organization,
            ORGANIZATION,
            "an organization name",
        ),
        ("--github-app-name", options.github_app_name, NAME, "letters, digits, spaces, hyphens"),
        ("--github-app-id", options.github_app_id, APP_ID, "digits only"),
    ):
        if value is not None and not pattern.match(value):
            raise _bad(flag, value, problem)
    if options.github_organization is not None and options.github_personal:
        raise CloudError(
            "The App can belong to your account or to an organization, not both: "
            "use --github-organization or --github-personal."
        )
    for flag, given in (
        ("--github-organization", options.github_organization is not None),
        ("--github-personal", options.github_personal),
        ("--github-app-name", options.github_app_name is not None),
    ):
        if given and chosen != "new":
            raise CloudError(f"{flag} goes with --github-app new.")
    for flag, given in (
        ("--github-app-id", options.github_app_id is not None),
        ("--github-app-key-file", options.github_app_key_file is not None),
    ):
        if given and chosen != "existing":
            raise CloudError(f"{flag} goes with --github-app existing.")
    if chosen == "skip" and options.github_allow is not None:
        raise CloudError("--github-allow does nothing with --github-app skip.")
    if chosen == "skip" and options.replace_github_app:
        raise CloudError("--replace-github-app does nothing with --github-app skip.")
    if options.github_allow is not None:
        _check_allow(options.github_allow)
    pem = None
    if chosen == "existing":
        if not interactive and (
            options.github_app_id is None or options.github_app_key_file is None
        ):
            raise CloudError(
                "--github-app existing without a terminal needs --github-app-id and "
                "--github-app-key-file."
            )
        if options.github_app_key_file is not None:
            try:
                pem = read_key(options.github_app_key_file)
                app_jwt(options.github_app_id or "1", pem)
            except PublishError as error:
                raise CloudError(f"I can't use that key file: {error}") from None
    return replace(options, key_pem=pem)


def _check_allow(text: str) -> None:
    value = text.strip()
    if value in ("all", "none"):
        return
    names = [part for part in value.replace(" ", ",").split(",") if part]
    bad = [name for name in names if not github_list.valid(name)]
    if not names or bad:
        raise _bad("--github-allow", text, "all, none, or owner/name entries separated by commas")


def request_from(options: AppOptions) -> Request:
    return Request(
        choice=options.github_app,
        organization=options.github_organization,
        personal=options.github_personal,
        name=options.github_app_name,
        app_id=options.github_app_id,
        key_file=options.github_app_key_file,
        replace=options.replace_github_app,
        allow=options.github_allow,
        key_pem=options.key_pem,
    )


def stored(ssm: Any) -> str:
    """`both`, `half` or `none`, found by name without reading a value."""
    try:
        found = ssm.describe_parameters(
            ParameterFilters=[
                {"Key": "Name", "Option": "Equals", "Values": [ID_PARAMETER, KEY_PARAMETER]}
            ]
        )
    except (ClientError, BotoCoreError):
        raise CloudError(
            "I couldn't look for the GitHub App's parameters. I changed nothing. Allow the "
            "profile to run ssm:DescribeParameters and run me again."
        ) from None
    names = {str(item["Name"]) for item in found.get("Parameters", [])}
    return "both" if len(names) == 2 else "half" if names else "none"


def screen_lines(ssm: Any, options: AppOptions) -> list[str]:
    """What the owner is told before typing yes. A skipped App reads nothing."""
    chosen = KINDS.get(options.github_app or "")
    if chosen == "skip":
        return [f"  GitHub App: skipped, as you asked. Run `{again()}` again to set it up."]
    try:
        held = stored(ssm)
    except CloudError:
        return [
            "  GitHub App: I couldn't look for its parameters, so I look after the install. "
            "That needs the profile to allow ssm:DescribeParameters."
        ]
    if options.replace_github_app:
        return [
            "  GitHub App: replace the stored one. After the install I check the new App with "
            "GitHub, and only then store its id and key over the old pair."
        ]
    if held == "both":
        return [
            "  GitHub App: its id and key are already stored. I check them with GitHub, and "
            "leave them alone if they work."
        ]
    if held == "half":
        return [
            "  GitHub App: only half of its details are stored. After the install I ask what to do."
        ]
    if chosen is None and not prompts.interactive():
        return [
            f"  GitHub App: there is no terminal to ask in, so I skip it. Run `{again()}` later."
        ]
    if chosen == "existing":
        return [
            "  GitHub App: after the install, I check the App you named with GitHub and store "
            "its id and private key in Parameter Store as secrets."
        ]
    skip = "" if chosen == "new" else " You can skip it."
    return [
        "  GitHub App: after the install, I open your browser so you can make the App relay "
        "uses to open pull requests. It takes a few clicks. I store its id and private key in "
        "Parameter Store as secrets, then you choose which repositories relay may use." + skip
    ]


def host_for(stand: StandIn | None) -> GitHubHost:
    return (
        GitHubHost(stand.app_github, stand.app_github)
        if stand and stand.app_github
        else GitHubHost()
    )


def run_step(run: Run, options: AppOptions) -> Step:
    """The step. An error or a signal is said and returned, so the rest of `up` still finishes."""
    tools = Tools(host=host_for(run.stand_in), environ=run.environ)
    say("")
    say("GitHub App")
    try:
        outcome = set_up(run.connection.client("ssm", quick=True), request_from(options), tools)
    except CloudError as error:
        warn(str(error))
        return Step(error=str(error))
    except (KeyboardInterrupt, Terminated) as stop:
        return Step(stop=stop)
    except Exception as error:
        text = (
            f"The GitHub App step stopped on something I didn't expect ({type(error).__name__}). "
            f"Whatever finished stays finished. Run `{again()}` again."
        )
        warn(text)
        return Step(error=text)
    return Step(outcome)


def closing(step: Step) -> list[str]:
    outcome = step.outcome
    if outcome is None and step.stop is not None:
        return [f"GitHub App: stopped before it finished. Run `{again()}` again."]
    if outcome is None:
        return [f"GitHub App: not finished, as said above. Run `{again()}` again."]
    if outcome.status == "ready":
        where = ", ".join(outcome.repositories)
        return [
            f"GitHub App: '{outcome.name}' is set up. relay can open pull requests in {where}. "
            "A publish that was waiting for it is tried again within the hour, or at once with "
            "Try again on the run."
        ]
    return [_missing[outcome.status].format(name=outcome.name, again=again())]


_missing = {
    "skipped": (
        "GitHub App: not set up, so relay can't open pull requests by itself. "
        "Run `{again}` again to set it up."
    ),
    "not_installed": (
        "GitHub App: '{name}' is made but not installed on any repository. Install it, then "
        "run `{again}` again."
    ),
    "permissions_missing": (
        "GitHub App: '{name}' is installed without the permissions relay needs. Accept them, "
        "then run `{again}` again."
    ),
    "not_listed": (
        "GitHub App: '{name}' is set up, but relay may not use any repository it is installed "
        "on yet. Run `{again}` again to choose them."
    ),
    "key_rejected": (
        "GitHub App: its stored key does not work. Run `{again}` again to replace it."
    ),
    "key_lost": (
        "GitHub App: made on GitHub, but relay has no key for it. Delete it as said above, then "
        "run `{again}` again."
    ),
    "clock_skewed": (
        "GitHub App: not checked, because this computer's clock is wrong. Fix it, then run "
        "`{again}` again."
    ),
    "unchecked": (
        "GitHub App: its details are saved, but GitHub has not confirmed them. Run `{again}` "
        "again to check."
    ),
}

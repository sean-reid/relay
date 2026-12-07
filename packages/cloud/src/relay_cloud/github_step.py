"""The GitHub App's part of `up`: what the screen says, the step itself, and the closing lines."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import prompts
from relay_cloud.errors import CloudError
from relay_cloud.github_app import Outcome, Request, Tools, set_up
from relay_cloud.github_host import GitHubHost
from relay_cloud.github_params import ID_PARAMETER, KEY_PARAMETER
from relay_cloud.prompts import say, warn
from relay_cloud.run import Run

AGAIN = "relay-cloud up"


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


@dataclass(frozen=True)
class Step:
    """How the App step ended: the outcome, or the error that stopped it."""

    outcome: Outcome | None = None
    error: str | None = None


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
    """What the owner is told before typing yes."""
    held = stored(ssm)
    if held == "both":
        return [
            "  GitHub App: its id and key are already stored. I check them with GitHub, and "
            "leave them alone if they work."
        ]
    if held == "half":
        return [
            "  GitHub App: only half of its details are stored. After the install I ask what to do."
        ]
    if options.github_app == "skip":
        return [f"  GitHub App: skipped, as you asked. Run {AGAIN} again to set it up."]
    if options.github_app is None and not prompts.interactive():
        return [f"  GitHub App: there is no terminal to ask in, so I skip it. Run {AGAIN} later."]
    if options.github_app in ("existing", "2"):
        return [
            "  GitHub App: after the install, I check the App you named with GitHub and store "
            "its id and private key in Parameter Store as secrets."
        ]
    return [
        "  GitHub App: after the install, I open your browser so you can make the App relay "
        "uses to open pull requests. It takes a few clicks. I store its id and private key in "
        "Parameter Store as secrets, then you choose which repositories relay may use. You "
        "can skip it."
    ]


def run_step(run: Run, options: AppOptions) -> Step:
    """The step. An error is said and returned, so the rest of `up` still finishes."""
    stand = run.stand_in
    host = (
        GitHubHost(stand.app_github, stand.app_github)
        if stand and stand.app_github
        else GitHubHost()
    )
    tools = Tools(host=host, environ=run.environ)
    say("")
    say("GitHub App")
    try:
        outcome = set_up(run.connection.client("ssm", quick=True), request_from(options), tools)
    except CloudError as error:
        warn(str(error))
        return Step(error=str(error))
    return Step(outcome)


def closing(step: Step) -> list[str]:
    outcome = step.outcome
    if outcome is None:
        return [f"GitHub App: not finished, as said above. Run {AGAIN} again."]
    if outcome.status == "ready":
        where = ", ".join(outcome.repositories)
        return [f"GitHub App: '{outcome.name}' is set up. relay can open pull requests in {where}."]
    return [_missing[outcome.status].format(name=outcome.name)]


_missing = {
    "skipped": (
        "GitHub App: not set up, so a run has no way to publish to GitHub. "
        f"Run {AGAIN} again to set it up."
    ),
    "not_installed": (
        "GitHub App: '{name}' is made but not installed on any repository. Install it, then "
        f"run {AGAIN} again."
    ),
    "permissions_missing": (
        "GitHub App: '{name}' is installed without the permissions relay needs. Accept them, "
        f"then run {AGAIN} again."
    ),
    "not_listed": (
        "GitHub App: '{name}' is set up, but relay may not use any repository it is installed "
        f"on yet. Run {AGAIN} again to choose them."
    ),
    "key_rejected": (f"GitHub App: its stored key does not work. Run {AGAIN} again to replace it."),
    "key_lost": (
        "GitHub App: made on GitHub, but relay has no key for it. Delete it as said above, then "
        f"run {AGAIN} again."
    ),
    "clock_skewed": (
        "GitHub App: not checked, because this computer's clock is wrong. Fix it, then run "
        f"{AGAIN} again."
    ),
    "unchecked": (
        f"GitHub App: its details are saved, but GitHub has not confirmed them. Run {AGAIN} "
        "again to check."
    ),
}

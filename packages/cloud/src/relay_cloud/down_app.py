"""The GitHub App's key in Parameter Store as `down` meets it: whether to keep it, and where the
App's settings are on GitHub, since relay can only remove the stored key and never the App."""

from dataclasses import dataclass
from typing import Any

from relay_cloud import github_params, prompts
from relay_cloud.errors import CloudError
from relay_cloud.github_calls import AppInfo, AsApp, UnavailableError
from relay_cloud.github_host import GitHubHost
from relay_cloud.removal import Marker

QUESTION = "Keep the GitHub App's key for a later install? [y/N] "


@dataclass(frozen=True)
class Choice:
    stored: bool = False
    keep: bool = False
    name: str = ""
    url: str = ""


def settings_url(host: GitHubHost, info: AppInfo) -> str:
    if info.owner_type == "Organization":
        return f"{host.web}/organizations/{info.owner}/settings/apps/{info.slug}"
    return f"{host.web}/settings/apps/{info.slug}"


def decide(ssm: Any, host: GitHubHost, keep: bool, marker: Marker | None) -> Choice:
    """A removal that began keeps the choice it was begun with. A new one asks, in a terminal,
    unless `--keep-github-app` answered; with no terminal and no flag the answer is no."""
    stored = github_params.read(ssm)
    if not stored.anything:
        return Choice(False)
    if marker is not None and not marker.cancelled_at:
        return Choice(True, marker.keep_app_key, marker.app_name, marker.app_url)
    name = url = ""
    unreachable = False
    if stored.key is not None:
        try:
            info = AsApp(host, stored.key).info()
            name, url = info.name, settings_url(host, info)
        except UnavailableError:
            unreachable = True
        except CloudError:
            pass
    if not keep and prompts.interactive():
        keep = prompts.yes_or_no(QUESTION)
    if unreachable and not keep:
        raise CloudError(
            "I couldn't reach GitHub for the App's address, and the key is the only way to find "
            "it. Run me again online, or pass --keep-github-app. I changed nothing."
        )
    return Choice(True, keep, name, url or f"{host.web}/settings/apps")

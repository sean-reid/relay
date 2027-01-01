"""What the cloud commands say that differs between a checkout and an installed release."""

import json

from relay_domain import installed
from relay_domain.commandline import from_checkout, relay_command


def _installed_version() -> str:
    """The version the wheel records, which marks a build between releases."""
    data = installed.packed("relay_cloud", "_deploy")
    if data is None:
        return installed.version_of("relay-cloud")
    return str(json.loads((data / "provenance.json").read_bytes())["version"])


def here(*, start: bool = False) -> str:
    """What a deploy is made from, as a message names it, at the start of a sentence or not."""
    if installed.from_wheel():
        return f"relay {_installed_version()}"
    return "This checkout" if start else "this checkout"


def bringing(head: str) -> str:
    if installed.from_wheel():
        return (
            f"I will bring this install to {here()}, which you have installed (commit {head[:12]})."
        )
    return f"I will bring this install to commit {head[:12]} of main."


def after_a_failed_check() -> str:
    again = f"`{from_checkout('cloud update')}`"
    if installed.from_wheel():
        return (
            f"Install a release that fixes it and run {again}, or install an earlier one and "
            f"run `{from_checkout('cloud update')} --allow-older`."
        )
    return (
        f"Run {again} again when a fix is on main, or check out an earlier commit and run "
        f"`{from_checkout('cloud update')} --allow-older`."
    )


def republish_by_hand() -> str:
    if installed.from_wheel():
        return "publish a version of the API function and move its live alias to it."
    return "run: uv run python scripts/deploy_api.py --republish --function NAME --check-url API_URL/health"


def get_the_release() -> str:
    return "Install the release" if installed.from_wheel() else "Check out the release"


def in_this_folder() -> str:
    return "" if installed.from_wheel() else " in this folder"


def from_this_checkout() -> str:
    return "" if installed.from_wheel() else ", from this checkout,"


def where_to_run() -> str:
    return "" if installed.from_wheel() else " from the relay checkout"


DIRTY_BUILD = (
    "This relay was built from files that differ from its commit, so what it would deploy is "
    "not a release anyone can name. I changed nothing. Install a release."
)


def unpublished(sha: str) -> str:
    return (
        f"{here(start=True)} was built from {sha[:12]}, which was not on relay's main branch, so the "
        "worker machine could not download it. I changed nothing. Install a release."
    )


def theirs(commit: str, version: str | None) -> str:
    """What AWS runs, with its version when a deploy noted one."""
    return f"relay {version} (commit {commit[:12]})" if version else f"commit {commit[:12]}"


def behind_install(who: str, commit: str, version: str | None, head: str, again: str) -> str:
    release, _, between = (version or "").partition("+")
    if not version:
        newer = "the newest relay release"
    elif between:
        newer = f"a relay release newer than {release}"
    else:
        newer = f"relay {release} or newer"
    return (
        f"The {who} runs {theirs(commit, version)}, and you have {here()} (commit {head[:12]}), "
        f"which does not contain it. I changed nothing. Install {newer}, then run "
        f"`{from_checkout('cloud update')}`. To go to {head[:12]} anyway, run `{again}`."
    )


def other_release(made_from: str, version: str | None, head: str) -> str:
    released = version is not None and "+" not in version
    wanted = f"relay {version}" if released else f"the release at {made_from[:12]}"
    return (
        f"{here(start=True)} is commit {head[:12]}, and the block was made from {made_from[:12]}. The "
        "dashboard I would upload must match the API the block made, so install "
        f"{wanted} and run `{relay_command('cloud finish')}` again. I changed nothing. After "
        f"`{from_checkout('cloud update')}` there is nothing left for `finish` to upload."
    )

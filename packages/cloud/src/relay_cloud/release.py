"""The release the worker installs: this checkout's HEAD, which the machine downloads from the
public repository, so it must be a commit on that repository's main."""

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from relay_cloud.aws import without_aws
from relay_cloud.errors import CloudError

REPOSITORY = "sean-reid/relay"
API = "https://api.github.com"
SHA = re.compile(r"^[0-9a-f]{40}$")
ON_MAIN = ("identical", "behind")
SECONDS = 20


def head(root: Path, environ: Mapping[str, str]) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env=without_aws(environ),
        )
    except (OSError, subprocess.SubprocessError):
        raise CloudError(f"I couldn't read the commit {root} is at.") from None
    found = done.stdout.strip()
    if not SHA.match(found):
        raise CloudError(f"{root} is at {found!r}, which is not a commit I can name.")
    return found


MAX_BYTES = 1 << 20


def _fetch(url: str, timeout: float = SECONDS) -> dict[str, Any]:
    request = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "relay-cloud"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        body = reply.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("the answer is larger than I will read")
    found = json.loads(body)
    return dict(found) if isinstance(found, dict) else {}


def _compare(sha: str, api: str) -> str | None:
    """GitHub's word for how the commit sits against main, or None when the repository has no
    such commit. The repository is public, so no credentials are sent."""
    try:
        return str(_fetch(f"{api}/repos/{REPOSITORY}/compare/main...{sha}").get("status"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise CloudError(
            f"GitHub answered {error.code} when I asked whether {sha[:12]} is on {REPOSITORY} "
            "main, so I can't tell. I changed nothing. Wait a few minutes and run me again."
        ) from None
    except (urllib.error.URLError, OSError, ValueError):
        raise CloudError(
            f"I couldn't reach GitHub to check that {sha[:12]} is on {REPOSITORY} main. "
            "The worker downloads that commit, so I won't go on without checking. "
            "I changed nothing. Run me again when you are online."
        ) from None


def require_on_main(sha: str, api: str = API) -> None:
    status = _compare(sha, api)
    if status in ON_MAIN:
        return
    if status is None:
        problem = f"which is not on github.com/{REPOSITORY} at all. Push it, or"
    else:
        problem = f"which is not on {REPOSITORY} main (GitHub says it is {status}). Merge it, or"
    raise CloudError(
        f"This checkout is at {sha[:12]}, {problem} check out a commit that is on main. The "
        "worker machine downloads exactly that commit from GitHub, and would power itself off "
        "without installing it. I changed nothing."
    )


def behind_main(sha: str, api: str = API, timeout: float = SECONDS) -> tuple[str, int] | None:
    """How the commit sits against main and how many commits main has that it lacks, or None
    when the repository has no such commit. Raises OSError, ValueError, HTTPException or
    HTTPError otherwise."""
    wanted = urllib.parse.quote(sha, safe="")
    try:
        found = _fetch(f"{api}/repos/{REPOSITORY}/compare/main...{wanted}?per_page=1", timeout)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    count = found.get("behind_by")
    return str(found.get("status")), count if isinstance(count, int) else 0


def newest_tag(api: str = API, timeout: float = SECONDS) -> str:
    """The tag of the repository's latest release, without a leading v."""
    tag = str(_fetch(f"{api}/repos/{REPOSITORY}/releases/latest", timeout).get("tag_name") or "")
    if not tag:
        raise ValueError("no tag")
    return tag.removeprefix("v")

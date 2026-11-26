import contextlib
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from relay_cli.publish import Found, GitHubCli, PullState

REPOSITORY = os.environ.get("RELAY_LIVE_PUBLISH_REPO", "")

pytestmark = pytest.mark.skipif(not REPOSITORY, reason="RELAY_LIVE_PUBLISH_REPO is not set")


@pytest.fixture(autouse=True)
def git_isolation() -> None:
    return


def _run(*command: str, cwd: Path | None = None, check: bool = True) -> str:
    done = subprocess.run(command, capture_output=True, text=True, check=check, cwd=cwd)
    return done.stdout.strip()


def _clean_up(branch: str, clone: Path) -> None:
    """Best effort: close whatever pull request names the branch, then delete the branch."""
    with contextlib.suppress(Exception):
        listing = _run(
            "gh", "pr", "list", "--repo", REPOSITORY, "--head", branch, "--state", "open",
            "--json", "url", check=False,
        )  # fmt: skip
        for item in json.loads(listing or "[]"):
            with contextlib.suppress(Exception):
                _run("gh", "pr", "close", item["url"], check=False)
    with contextlib.suppress(Exception):
        _run("git", "push", "--quiet", "origin", "--delete", branch, cwd=clone, check=False)


def test_the_github_cli_finds_and_opens_a_pull_request(tmp_path: Path) -> None:
    base = json.loads(_run("gh", "repo", "view", REPOSITORY, "--json", "defaultBranchRef"))[
        "defaultBranchRef"
    ]["name"]
    branch = f"relay/live-{uuid.uuid4().hex[:8]}"
    clone = tmp_path / "clone"
    _run("gh", "repo", "clone", REPOSITORY, str(clone))
    _run("git", "switch", "--quiet", "-c", branch, cwd=clone)
    _run("git", "commit", "--quiet", "--allow-empty", "-m", "test: live publish check", cwd=clone)
    try:
        _run("git", "push", "--quiet", "origin", branch, cwd=clone)
        head = _run("git", "rev-parse", "HEAD", cwd=clone)
        pulls = GitHubCli()
        assert pulls.find(REPOSITORY, branch, base) == ()
        url = pulls.open(REPOSITORY, branch, base, "Live publish check", "Opened by a test.\n")
        assert pulls.find(REPOSITORY, branch, base) == (Found(url, PullState.OPEN, head),)
    finally:
        _clean_up(branch, clone)

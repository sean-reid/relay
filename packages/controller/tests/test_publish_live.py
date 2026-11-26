import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from relay_cli.publish import GitHubCli

REPOSITORY = os.environ.get("RELAY_LIVE_PUBLISH_REPO", "")

pytestmark = pytest.mark.skipif(not REPOSITORY, reason="RELAY_LIVE_PUBLISH_REPO is not set")


@pytest.fixture(autouse=True)
def git_isolation() -> None:
    return


def _run(*command: str, cwd: Path | None = None) -> str:
    done = subprocess.run(command, capture_output=True, text=True, check=True, cwd=cwd)
    return done.stdout.strip()


def test_the_github_cli_finds_and_opens_a_pull_request(tmp_path: Path) -> None:
    base = json.loads(_run("gh", "repo", "view", REPOSITORY, "--json", "defaultBranchRef"))[
        "defaultBranchRef"
    ]["name"]
    branch = f"relay/live-{uuid.uuid4().hex[:8]}"
    clone = tmp_path / "clone"
    _run("gh", "repo", "clone", REPOSITORY, str(clone))
    _run("git", "switch", "--quiet", "-c", branch, cwd=clone)
    _run("git", "commit", "--quiet", "--allow-empty", "-m", "test: live publish check", cwd=clone)
    _run("git", "push", "--quiet", "origin", branch, cwd=clone)
    pulls = GitHubCli()
    url = None
    try:
        assert pulls.find(REPOSITORY, branch, base) is None
        url = pulls.open(REPOSITORY, branch, base, "Live publish check", "Opened by a test.\n")
        assert pulls.find(REPOSITORY, branch, base) == url
    finally:
        if url is not None:
            _run("gh", "pr", "close", url, "--delete-branch")
        else:
            _run("git", "push", "--quiet", "origin", "--delete", branch, cwd=clone)

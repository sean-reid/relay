import contextlib
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from relay_cli.github_app import Api, configuration, sign_in
from relay_cli.publish import Found, GitHubCli, PullState, push_environment

REPOSITORY = os.environ.get("RELAY_LIVE_PUBLISH_REPO", "")

APP_SETTINGS = ("RELAY_GITHUB_APP_ID", "RELAY_GITHUB_APP_KEY_FILE")
APP_READY = bool(REPOSITORY) and all(os.environ.get(name) for name in APP_SETTINGS)
owner_only = pytest.mark.skipif(not REPOSITORY, reason="RELAY_LIVE_PUBLISH_REPO is not set")
app_only = pytest.mark.skipif(
    not APP_READY, reason="RELAY_LIVE_PUBLISH_REPO and the GitHub App settings are not all set"
)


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


@owner_only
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


def _clean_up_as_app(branch: str, clone: Path, env: dict[str, str], token: str) -> None:
    """Best effort, so a failure here never hides the test's own."""
    owner = REPOSITORY.split("/")[0]
    with contextlib.suppress(Exception):
        api = Api(configuration().api, token)
        listing = api.send("GET", f"/repos/{REPOSITORY}/pulls?state=open&head={owner}:{branch}")
        for item in listing.json():
            with contextlib.suppress(Exception):
                api.send(
                    "PATCH", f"/repos/{REPOSITORY}/pulls/{item['number']}", {"state": "closed"}
                )
    with contextlib.suppress(Exception):
        subprocess.run(
            ["git", "push", "--quiet", "origin", "--delete", branch],
            cwd=clone, env=env, capture_output=True, check=False,
        )  # fmt: skip


@app_only
def test_the_app_pushes_over_https_and_opens_a_pull_request(tmp_path: Path) -> None:
    token, pulls = sign_in(REPOSITORY)
    branch = f"relay/live-{uuid.uuid4().hex[:8]}"
    clone = tmp_path / "clone"
    home = tmp_path / "home"
    home.mkdir()
    env = push_environment(token, home)
    try:
        subprocess.run(
            ["git", "clone", "--quiet", f"https://github.com/{REPOSITORY}.git", str(clone)],
            env=env, capture_output=True, check=True,
        )  # fmt: skip
        head_ref = _run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=clone)
        base = head_ref.removeprefix("origin/")
        _run("git", "switch", "--quiet", "-c", branch, cwd=clone)
        _run("git", "commit", "--quiet", "--allow-empty", "-m", "test: live app check", cwd=clone)
        subprocess.run(
            ["git", "push", "--quiet", "origin", branch],
            cwd=clone, env=env, capture_output=True, check=True,
        )  # fmt: skip
        head = _run("git", "rev-parse", "HEAD", cwd=clone)
        assert pulls.find(REPOSITORY, branch, base) == ()
        opened = pulls.open(REPOSITORY, branch, base, "Live app check", "Opened by a test.\n")
        assert pulls.find(REPOSITORY, branch, base) == (Found(opened, PullState.OPEN, head),)
    finally:
        _clean_up_as_app(branch, clone, env, token)
        pulls.close()

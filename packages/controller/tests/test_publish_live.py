import ast
import contextlib
import json
import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay_cli.github_app import Api, AppSession, configuration
from relay_cli.publish import Found, GitHubCli, PullState, push_environment
from relay_controller.workspace import commit_environment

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


PLACEHOLDER = "relay@localhost.invalid"


COMMITTING = frozenset({"commit", "commit-tree", "merge", "cherry-pick", "revert", "rebase", "am"})


class _PlaceholderEnvironment(dict[str, str]):
    """The only environment a git command that creates commits may run in."""


def _run(
    *command: str,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> str:
    if command[:1] == ("git",) and COMMITTING.intersection(command):
        assert isinstance(env, _PlaceholderEnvironment), (
            "a commit must use the placeholder identity"
        )
        assert env["GIT_AUTHOR_EMAIL"] == env["GIT_COMMITTER_EMAIL"] == PLACEHOLDER
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    done = subprocess.run(command, capture_output=True, text=True, check=check, cwd=cwd, env=env)
    return done.stdout.strip()


def commit_test_change(clone: Path) -> None:
    """An empty commit that uses no ambient git configuration, checked before anything is pushed."""
    env = _PlaceholderEnvironment(PATH=os.environ["PATH"], **commit_environment(datetime.now(UTC)))
    _run(
        "git", "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty",
        "-m", "test: live publish check", cwd=clone, env=env,
    )  # fmt: skip
    emails = _run("git", "log", "-1", "--format=%ae %ce", cwd=clone, env=env)
    assert emails == f"{PLACEHOLDER} {PLACEHOLDER}", "the test commit carries a real identity"


def test_no_git_command_in_this_module_commits_outside_the_helper() -> None:
    tree = ast.parse(Path(__file__).read_text())
    allowed: set[int] = set()
    for node in tree.body:
        is_helper = isinstance(node, ast.FunctionDef) and node.name == "commit_test_change"
        is_list = isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "COMMITTING" for target in node.targets
        )
        if is_helper or is_list:
            allowed.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    found = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in COMMITTING
        and node.lineno not in allowed
    ]
    assert found == []


def test_a_commit_without_the_placeholder_environment_is_refused(tmp_path: Path) -> None:
    for env in (None, dict(os.environ), commit_environment(datetime.now(UTC))):
        with pytest.raises(AssertionError, match="placeholder"):
            _run("git", *sorted(COMMITTING), cwd=tmp_path, env=env)
    assert _run("git", "log", cwd=tmp_path, check=False) == ""


def test_the_live_test_commit_carries_only_the_placeholder_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Someone\n\temail = someone@example.com\n")
    for name, value in {"HOME": str(home), "GIT_AUTHOR_EMAIL": "someone@example.com"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    clone = tmp_path / "clone"
    clone.mkdir()
    _run("git", "init", "--quiet", cwd=clone)
    _run("git", "config", "user.email", "local@example.com", cwd=clone)
    _run("git", "config", "commit.gpgsign", "true", cwd=clone)
    commit_test_change(clone)
    assert _run("git", "log", "-1", "--format=%an <%ae> %cn <%ce>", cwd=clone) == (
        f"relay <{PLACEHOLDER}> relay <{PLACEHOLDER}>"
    )
    assert "gpgsig" not in _run("git", "cat-file", "-p", "HEAD", cwd=clone)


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
    commit_test_change(clone)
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
    pulls = AppSession(REPOSITORY, configuration())
    token = pulls.token()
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
        commit_test_change(clone)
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

import ast
import contextlib
import json
import os
import subprocess
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay_controller.identity import CommitIdentity
from relay_controller.workspace import commit_environment
from relay_publish.github_app import Api, AppSession, configuration
from relay_publish.publish import Found, GitHubCli, PullState, push_environment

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


def _allowed(name: str, email: str) -> CommitIdentity:
    """The placeholder or an App bot; anything else raises."""
    return CommitIdentity(name, email)


GIT = "git"
ALLOWED = frozenset(
    {"clone", "switch", "push", "rev-parse", "symbolic-ref", "log", "cat-file", "init", "config"}
)
SETTINGS = ("commit.gpgsign=false",)


class _PlaceholderEnvironment(dict[str, str]):
    """The only environment the one commit these tests make may run in."""


def _split(command: Sequence[str]) -> tuple[list[str], str | None]:
    """The -c settings before a git command's subcommand, and the subcommand."""
    settings: list[str] = []
    items = iter(command[1:])
    for item in items:
        if item == "-c":
            settings.append(next(items, ""))
        elif item == "-C":
            next(items, None)
        elif not item.startswith("-"):
            return settings, item
    return settings, None


def _guard(command: Sequence[str], env: dict[str, str] | None) -> None:
    if command[:1] != (GIT,):
        return
    settings, verb = _split(command)
    assert all(setting in SETTINGS for setting in settings), "git -c is limited to signing off"
    if verb == "commit":
        assert isinstance(env, _PlaceholderEnvironment), (
            "a commit must use an identity the live tests allow"
        )
        author = _allowed(env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"])
        assert author == _allowed(env["GIT_COMMITTER_NAME"], env["GIT_COMMITTER_EMAIL"])
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        return
    assert verb in ALLOWED, f"git {verb} is not one the live tests use"


def _run(
    *command: str,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> str:
    _guard(command, env)
    done = subprocess.run(command, capture_output=True, text=True, check=check, cwd=cwd, env=env)
    return done.stdout.strip()


def commit_test_change(clone: Path) -> None:
    """An empty commit that uses no ambient git configuration, checked before anything is pushed."""
    env = _PlaceholderEnvironment(PATH=os.environ["PATH"], **commit_environment(datetime.now(UTC)))
    _run(
        "git", "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty",
        "-m", "test: live publish check", cwd=clone, env=env,
    )  # fmt: skip
    shown = _run("git", "log", "-1", "--format=%an <%ae>|%cn <%ce>", cwd=clone, env=env)
    author, committer = shown.split("|")
    assert CommitIdentity.parse(author) == CommitIdentity.parse(committer), (
        "the test commit carries a real identity"
    )


def _literal_git_commands(tree: ast.Module) -> list[tuple[int, list[str], bool]]:
    """Every literal git command in the module: its line, its leading literals, and whether
    anything non-literal came before its subcommand."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_run":
            args = node.args
        elif isinstance(node, ast.List | ast.Tuple):
            args = node.elts
        else:
            continue
        if not args or not (isinstance(args[0], ast.Constant) and args[0].value == "git"):
            continue
        words: list[str] = []
        for arg in args:
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                break
            words.append(arg.value)
        settings, verb = _split(words)
        complete = verb is not None and len(words) > len(settings)
        found.append((node.lineno, words, complete))
    return found


def test_every_git_command_in_this_module_is_on_the_allow_list() -> None:
    tree = ast.parse(Path(__file__).read_text())
    commands = _literal_git_commands(tree)
    assert commands
    outside = [
        line
        for line, words, complete in commands
        if not complete or _split(words)[1] not in ALLOWED | {"commit"}
    ]
    assert outside == []
    commits = [line for line, words, _ in commands if _split(words)[1] == "commit"]
    helper = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "commit_test_change"
    )
    assert all(helper.lineno <= line <= (helper.end_lineno or 0) for line in commits)
    direct = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in ("run", "Popen", "call", "check_call", "check_output")
        and getattr(node.value, "id", "") == "subprocess"
    ]
    runner = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_run"
    )
    assert [line for line in direct if not runner.lineno <= line <= (runner.end_lineno or 0)] == []


REFUSED = ("commit", "commit-tree", "tag", "stash", "pull", "notes", "replace", "merge", "am")


def test_a_git_command_off_the_list_is_refused_and_the_repository_does_not_move(
    tmp_path: Path,
) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    _run("git", "init", "--quiet", cwd=clone)
    commit_test_change(clone)
    before = (
        _run("git", "rev-parse", "HEAD", cwd=clone),
        _run("git", "log", "--format=%H", cwd=clone),
    )
    for env in (None, dict(os.environ), commit_environment(datetime.now(UTC))):
        for verb in REFUSED:
            with pytest.raises(AssertionError):
                _run(*(GIT, verb, "--help"), cwd=clone, env=env)
    with pytest.raises(AssertionError, match="limited to signing off"):
        _run(*(GIT, "-c", "alias.log=commit", "log"), cwd=clone)
    after = (
        _run("git", "rev-parse", "HEAD", cwd=clone),
        _run("git", "log", "--format=%H", cwd=clone),
    )
    assert after == before
    assert not any((clone / ".git" / "refs" / "tags").iterdir())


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
        _run(
            "git", "push", "--quiet", "origin", "--delete", branch, cwd=clone, env=env, check=False
        )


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
        _run("git", "clone", "--quiet", f"https://github.com/{REPOSITORY}.git", str(clone), env=env)
        head_ref = _run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=clone)
        base = head_ref.removeprefix("origin/")
        _run("git", "switch", "--quiet", "-c", branch, cwd=clone)
        commit_test_change(clone)
        _run("git", "push", "--quiet", "origin", branch, cwd=clone, env=env)
        head = _run("git", "rev-parse", "HEAD", cwd=clone)
        assert pulls.find(REPOSITORY, branch, base) == ()
        opened = pulls.open(REPOSITORY, branch, base, "Live app check", "Opened by a test.\n")
        assert pulls.find(REPOSITORY, branch, base) == (Found(opened, PullState.OPEN, head),)
    finally:
        _clean_up_as_app(branch, clone, env, token)
        pulls.close()

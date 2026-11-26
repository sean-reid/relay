import base64
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from fake_github import APP_ID, FakeGitHub, private_pem
from memory_pulls import MemoryPulls
from slice_support import OWNER, scripted, submit_local_slice
from typer.testing import CliRunner

import relay_cli.main as cli
from relay_cli.main import app
from relay_cli.publish import (
    PublishError,
    PullState,
    branch_name,
    default_remote,
    publish,
    push_environment,
)
from relay_controller.local import carry
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.local import CANDIDATE_FILE, LocalStore
from relay_store.report import build, render, status
from repo_fixture import Repo, isolated_git

NOW = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
runner = CliRunner()


def _git(directory: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class Template(NamedTuple):
    root: Path
    run_id: str


@pytest.fixture(scope="module")
def carried(tmp_path_factory: pytest.TempPathFactory) -> Template:
    """One run carried to publishing, copied for each test that needs one."""
    root = tmp_path_factory.mktemp("carried")
    with isolated_git(tmp_path_factory.mktemp("home")):
        project = root / "project"
        project.mkdir()
        repo = Repo(project)
        repo.git("init", "--quiet")
        repo.write("README.md", "# demo\n")
        repo.write("src/api.txt", "nothing yet\n")
        repo.commit("initial")
        store = LocalStore(root / "store")
        run_id = submit_local_slice(repo, store)
        ticks = iter(range(100_000))
        run = carry(store, run_id, scripted(), lambda: START + timedelta(seconds=next(ticks)))
        assert run.state is RunState.PUBLISHING
        remote = root / "remote.git"
        _git(root, "init", "--quiet", "--bare", str(remote))
        repo.git("push", "--quiet", str(remote), "HEAD:refs/heads/main")
    own = str(root).encode()
    assert not [
        p
        for p in root.rglob("*")
        if p.is_file() and p.name != "FETCH_HEAD" and own in p.read_bytes()
    ]
    return Template(root, run_id)


class Published:
    def __init__(self, root: Path, run_id: str) -> None:
        self.root = root
        self.repo = Repo(root / "project")
        self.store = LocalStore(root / "store")
        self.remote = root / "remote.git"
        self.run_id = run_id
        self.pulls = MemoryPulls(self.remote)
        self.branch = branch_name(run_id)

    @property
    def head(self) -> str:
        candidate = self.store.candidate(self.run_id)
        assert candidate is not None
        return candidate.head

    def go(self, store: LocalStore | None = None, token: str | None = None) -> str:
        done = publish(
            store or self.store, self.run_id, self.pulls, OWNER, NOW, str(self.remote), token
        )
        return done.url

    def run(self) -> RunRecord:
        return self.store.run(self.run_id)

    def remote_branch(self) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", "--quiet", self.branch],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip()

    def command(self, *args: str) -> Any:
        identity = ["--as", "owner"] if args[0] == "publish" else []
        return runner.invoke(app, [*args, *identity, "--store", str(self.store.root)])


@pytest.fixture
def ready(carried: Template, tmp_path: Path) -> Published:
    copy = tmp_path / "copy"
    shutil.copytree(carried.root, copy, symlinks=True)
    return Published(copy, carried.run_id)


@pytest.fixture
def through_the_command(ready: Published, monkeypatch: pytest.MonkeyPatch) -> Published:
    monkeypatch.setattr(cli, "GitHubCli", lambda: ready.pulls)
    return ready


class FailingAdvance(LocalStore):
    def advance(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("the disk went away")


def test_a_publishing_run_is_pushed_opened_and_moved(ready: Published) -> None:
    url = ready.go()
    assert ready.remote_branch() == ready.head
    (pull,) = ready.pulls.opened
    assert (pull.repository, pull.head, pull.base) == ("OWNER/REPO", ready.branch, "main")
    assert pull.title == f"local-slice: 3 tasks from run {ready.run_id[:8]}"
    assert pull.body.startswith(f"# Run {ready.run_id}")
    assert url == pull.url
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    last = ready.store.events(ready.run_id)[-1]
    assert (last.new_state, last.evidence, last.actor) == ("completed_with_pr", (url,), OWNER)


def test_the_report_and_status_show_the_pull_request(ready: Published) -> None:
    url = ready.go()
    data = build(ready.store, ready.run_id)
    assert data["pull_request"] == url
    assert f"pull request  {url}" in status(data)
    assert f"- Pull request {url}" in render(data)


def test_a_second_call_changes_nothing(ready: Published) -> None:
    url = ready.go()
    events = ready.store.events(ready.run_id)
    remote = _git(ready.remote, "for-each-ref")
    assert ready.go() == url
    assert ready.store.events(ready.run_id) == events
    assert _git(ready.remote, "for-each-ref") == remote
    assert len(ready.pulls.opened) == 1


def test_a_crash_after_the_push_resumes(ready: Published) -> None:
    ready.pulls.fail_open = True
    with pytest.raises(ConnectionError):
        ready.go()
    assert ready.remote_branch() == ready.head
    assert ready.run().state is RunState.PUBLISHING
    ready.pulls.fail_open = False
    url = ready.go()
    assert [pull.url for pull in ready.pulls.opened] == [url]
    assert ready.run().state is RunState.COMPLETED_WITH_PR


def test_a_crash_after_the_pull_request_resumes(ready: Published) -> None:
    with pytest.raises(OSError, match="disk"):
        ready.go(FailingAdvance(ready.store.root))
    assert len(ready.pulls.opened) == 1
    assert ready.run().state is RunState.PUBLISHING
    url = ready.go()
    assert [pull.url for pull in ready.pulls.opened] == [url]
    assert ready.run().state is RunState.COMPLETED_WITH_PR


def test_a_pull_request_merged_before_the_move_is_recorded(ready: Published) -> None:
    with pytest.raises(OSError, match="disk"):
        ready.go(FailingAdvance(ready.store.root))
    (pull,) = ready.pulls.opened
    ready.pulls.states[pull.url] = PullState.MERGED
    _git(ready.remote, "branch", "--delete", "--force", ready.branch)
    assert ready.go() == pull.url
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    assert ready.store.events(ready.run_id)[-1].evidence == (pull.url,)
    assert ready.remote_branch() == ""
    assert len(ready.pulls.opened) == 1


def test_a_pull_request_the_owner_closed_is_not_reopened(ready: Published) -> None:
    with pytest.raises(OSError, match="disk"):
        ready.go(FailingAdvance(ready.store.root))
    (pull,) = ready.pulls.opened
    ready.pulls.states[pull.url] = PullState.CLOSED
    _git(ready.remote, "branch", "--delete", "--force", ready.branch)
    with pytest.raises(PublishError, match="closed") as refused:
        ready.go()
    assert pull.url in str(refused.value)
    assert "the owner closed it" in str(refused.value)
    assert ready.remote_branch() == ""
    assert len(ready.pulls.opened) == 1
    assert ready.run().state is RunState.PUBLISHING


def _elsewhere(ready: Published) -> str:
    ready.repo.write("older.txt", "an older run\n")
    return ready.repo.commit("an older run")


@pytest.mark.parametrize("state", [PullState.MERGED, PullState.CLOSED])
def test_a_settled_pull_request_at_another_commit_is_ignored(
    ready: Published, state: PullState
) -> None:
    older = ready.pulls.plant("OWNER/REPO", ready.branch, "main", state, _elsewhere(ready))
    url = ready.go()
    assert url != older
    assert [pull.url for pull in ready.pulls.opened] == [url]
    assert ready.remote_branch() == ready.head
    assert ready.run().state is RunState.COMPLETED_WITH_PR


def test_an_open_pull_request_at_another_commit_means_the_branch_is_taken(
    ready: Published,
) -> None:
    older = ready.pulls.plant("OWNER/REPO", ready.branch, "main", PullState.OPEN, _elsewhere(ready))
    with pytest.raises(PublishError, match="taken") as refused:
        ready.go()
    assert older in str(refused.value)
    assert ready.remote_branch() == ""
    assert not ready.pulls.opened
    assert ready.run().state is RunState.PUBLISHING


def test_a_merged_pull_request_outranks_a_closed_one_whatever_the_order(
    ready: Published,
) -> None:
    ready.pulls.plant("OWNER/REPO", ready.branch, "main", PullState.CLOSED, ready.head)
    merged = ready.pulls.plant("OWNER/REPO", ready.branch, "main", PullState.MERGED, ready.head)
    assert ready.go() == merged
    assert not ready.pulls.opened
    assert ready.remote_branch() == ""
    assert ready.run().state is RunState.COMPLETED_WITH_PR


def test_a_run_that_is_not_publishing_is_refused(
    repo: Repo, store: LocalStore, tmp_path: Path
) -> None:
    run_id = submit_local_slice(repo, store)
    pulls = MemoryPulls(tmp_path / "nowhere.git")
    with pytest.raises(PublishError, match="queued"):
        publish(store, run_id, pulls, OWNER, NOW, str(tmp_path / "nowhere.git"))
    assert not pulls.opened
    result = runner.invoke(app, ["publish", run_id, "--as", "owner", "--store", str(store.root)])
    assert result.exit_code == 1
    assert "queued" in result.output


def test_a_branch_at_another_commit_is_refused(ready: Published) -> None:
    ready.repo.write("other.txt", "elsewhere\n")
    other = ready.repo.commit("something else")
    ready.repo.git("push", "--quiet", str(ready.remote), f"{other}:refs/heads/{ready.branch}")
    with pytest.raises(PublishError, match="already has"):
        ready.go()
    assert ready.remote_branch() == other
    assert not ready.pulls.opened
    assert ready.run().state is RunState.PUBLISHING


def test_a_target_that_moved_is_noted_at_the_top(ready: Published) -> None:
    ready.repo.write("later.txt", "after the run began\n")
    later = ready.repo.commit("later")
    ready.repo.git("push", "--quiet", str(ready.remote), f"{later}:refs/heads/main")
    ready.go()
    (pull,) = ready.pulls.opened
    first = pull.body.splitlines()[0]
    assert first.startswith("`main` has moved from ")
    assert later[:12] in first
    assert "combined checks ran on the old base" in first
    assert ready.remote_branch() == ready.head


def test_the_push_uses_the_callers_environment_and_rewrites_nothing(
    ready: Published, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = tmp_path / "hook-env"
    hook = ready.remote / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\nenv > '{seen}'\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("RELAY_PUSH_PROBE", "owner-environment")
    ready.go()
    received = dict(line.split("=", 1) for line in seen.read_text().splitlines() if "=" in line)
    assert received["RELAY_PUSH_PROBE"] == "owner-environment"
    assert not any("localhost.invalid" in value for value in received.values())
    assert not any(key.startswith(("GIT_AUTHOR", "GIT_COMMITTER")) for key in received)

    workspace = ready.store.workspace(ready.run_id) / "repo.git"
    log = ("log", "--format=%H %an <%ae> %cn <%ce>", ready.head)
    assert _git(ready.remote, *log) == _git(workspace, *log)


PROBES = {
    "RELAY_PUSH_PROBE": "owner-environment",
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "GIT_SSH_COMMAND": "ssh -i /tmp/personal-key",
    "GH_TOKEN": "personal-gh-token",
    "GITHUB_TOKEN": "personal-github-token",
    "GIT_ASKPASS": "/tmp/askpass",
}
TOKEN = "ghs_installation_token_for_tests"


def _dump_environment(ready: Published, seen: Path) -> None:
    hook = ready.remote / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\nenv > '{seen}'\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


def test_the_app_push_runs_in_a_clean_environment_and_puts_the_token_in_no_argv(
    ready: Published, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = tmp_path / "hook-env"
    _dump_environment(ready, seen)
    for name, value in PROBES.items():
        monkeypatch.setenv(name, value)
    caller_home = os.environ["HOME"]
    argv: list[list[str]] = []
    real = subprocess.run

    def recording(command: Any, *args: Any, **kwargs: Any) -> Any:
        argv.append([str(part) for part in command])
        return real(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording)
    ready.go(token=TOKEN)
    received = dict(line.split("=", 1) for line in seen.read_text().splitlines() if "=" in line)
    assert not set(PROBES) & set(received)
    assert received["HOME"] != caller_home
    assert received["PATH"].endswith(os.environ["PATH"])
    assert not any(key.startswith(("GIT_AUTHOR", "GIT_COMMITTER")) for key in received)
    assert not any("Fixture Author" in value for value in received.values())
    pushes = [command for command in argv if "push" in command]
    assert pushes
    assert not any(TOKEN in part for command in argv for part in command)
    assert ready.remote_branch() == ready.head


def test_the_app_push_environment_reads_no_global_or_system_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in PROBES.items():
        monkeypatch.setenv(name, value)
    home = tmp_path / "home"
    home.mkdir()
    env = push_environment(TOKEN, home)
    assert set(env) == {
        "PATH",
        "HOME",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_TERMINAL_PROMPT",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_KEY_1",
        "GIT_CONFIG_VALUE_1",
    }
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = subprocess.run(
        ["git", "config", "--show-origin", "--list"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        cwd=elsewhere,
    )
    lines = done.stdout.splitlines()
    assert lines
    assert all(line.startswith("command line:") for line in lines)
    assert "credential.helper=" in done.stdout
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert f"http.https://github.com/.extraheader=Authorization: Basic {header}" in done.stdout
    assert list(home.iterdir()) == []


def test_the_app_remote_defaults_to_https_and_the_owner_remote_to_ssh() -> None:
    assert default_remote("OWNER/REPO", True) == "https://github.com/OWNER/REPO.git"
    assert default_remote("OWNER/REPO") == "git@github.com:OWNER/REPO.git"


def test_a_remote_that_looks_like_an_option_is_refused_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a subprocess ran")

    monkeypatch.setattr(subprocess, "run", forbidden)
    result = runner.invoke(
        app,
        ["publish", "abcd1234", "--store", str(tmp_path), "--remote=--upload-pack=touch pwned"],
    )
    assert result.exit_code == 1
    assert "starts with a dash" in result.output
    assert not (tmp_path / "pwned").exists()


def test_the_command_publishes_to_a_relative_remote(
    through_the_command: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = through_the_command
    monkeypatch.chdir(ready.root)
    result = ready.command("publish", ready.run_id, "--remote", "./remote.git")
    assert result.exit_code == 0, result.output
    assert ready.remote_branch() == ready.head
    assert result.output == f"published as owner\n{ready.branch}  {ready.pulls.opened[0].url}\n"


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    fake.installed.add("OWNER/REPO")
    fake.start()
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(fake.key))
    key.chmod(0o600)
    monkeypatch.setenv("RELAY_GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("RELAY_GITHUB_APP_KEY_FILE", str(key))
    monkeypatch.setenv("RELAY_GITHUB_API", fake.url)
    yield fake
    fake.stop()


def _as_app(ready: Published, *args: str) -> Any:
    return runner.invoke(
        app,
        [
            "publish",
            ready.run_id,
            "--remote",
            str(ready.remote),
            *args,
            "--store",
            str(ready.store.root),
        ],
    )


def test_the_command_publishes_as_the_app_through_the_api_by_default(
    ready: Published, github: FakeGitHub
) -> None:
    result = _as_app(ready)
    assert result.exit_code == 0, result.output
    (pull,) = github.pulls
    assert (pull["repository"], pull["branch"], pull["base"]) == (
        "OWNER/REPO",
        ready.branch,
        "main",
    )
    assert result.output == f"published as app\n{ready.branch}  {pull['html_url']}\n"
    assert github.minted == [
        {"repositories": ["REPO"], "permissions": {"contents": "write", "pull_requests": "write"}}
    ]
    assert ready.remote_branch() == ready.head
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    sent = len(github.requests)
    again = _as_app(ready)
    assert again.output == f"{ready.branch}  {pull['html_url']}\n"
    assert len(github.requests) == sent


def test_a_run_that_is_refused_never_reaches_github(
    repo: Repo, store: LocalStore, tmp_path: Path, github: FakeGitHub
) -> None:
    run_id = submit_local_slice(repo, store)
    result = runner.invoke(app, ["publish", run_id, "--store", str(store.root)])
    assert result.exit_code == 1
    assert "queued" in result.output
    assert github.requests == []


def test_a_run_with_no_candidate_never_reaches_github(ready: Published, github: FakeGitHub) -> None:
    (ready.store.root / "runs" / ready.run_id / CANDIDATE_FILE).unlink()
    result = _as_app(ready)
    assert result.exit_code == 1
    assert "has no candidate" in result.output
    assert github.requests == []


def test_a_candidate_missing_from_the_workspace_never_reaches_github(
    ready: Published, github: FakeGitHub
) -> None:
    workspace = ready.store.workspace(ready.run_id) / "repo.git"
    shutil.rmtree(workspace)
    _git(workspace.parent, "init", "--quiet", "--bare", str(workspace))
    result = _as_app(ready)
    assert result.exit_code == 1
    assert "does not hold the candidate" in result.output
    assert github.requests == []
    assert ready.remote_branch() == ""


@pytest.mark.parametrize(
    "remote", ["git@evil.example:OWNER/REPO.git", "https://evil.example/OWNER/REPO.git", "origin"]
)
def test_the_apps_token_cannot_be_aimed_at_another_remote(
    ready: Published, github: FakeGitHub, remote: str
) -> None:
    result = runner.invoke(
        app, ["publish", ready.run_id, "--remote", remote, "--store", str(ready.store.root)]
    )
    assert result.exit_code == 1
    assert "nothing was pushed" in result.output
    assert github.requests == []
    assert ready.run().state is RunState.PUBLISHING


def test_an_unexpected_failure_prints_the_class_and_nothing_else(
    ready: Published, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"boom {TOKEN} {args!r}")

    monkeypatch.setattr(cli, "publish_run", explode)
    result = _as_app(ready)
    assert result.exit_code == 1
    assert result.output == "publish failed unexpectedly (RuntimeError)\n"
    assert TOKEN not in result.output


@pytest.mark.parametrize("base", ["not a url", "http://[::1", "http://127.0.0.1:1"])
def test_a_bad_api_base_is_a_plain_refusal(
    ready: Published, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    monkeypatch.setenv("RELAY_GITHUB_API", base)
    result = _as_app(ready)
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "RELAY_GITHUB_API" in result.output or "could not be reached" in result.output
    assert ready.run().state is RunState.PUBLISHING


def test_git_output_never_carries_the_credential_into_a_message(
    ready: Published, tmp_path: Path
) -> None:
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    hook = ready.remote / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho 'saw {TOKEN} and {header}' >&2\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(PublishError, match="redacted") as refused:
        ready.go(token=TOKEN)
    assert TOKEN not in str(refused.value)
    assert header not in str(refused.value)


def test_the_app_is_refused_without_its_configuration(
    ready: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("RELAY_GITHUB_APP_KEY_FILE", raising=False)
    result = runner.invoke(
        app,
        ["publish", ready.run_id, "--remote", str(ready.remote), "--store", str(ready.store.root)],
    )
    assert result.exit_code == 1
    for needle in ("RELAY_GITHUB_APP_ID", "RELAY_GITHUB_APP_KEY_FILE", "--as owner"):
        assert needle in result.output
    assert ready.remote_branch() == ""
    assert ready.run().state is RunState.PUBLISHING


def test_an_unknown_identity_is_a_usage_error(ready: Published) -> None:
    result = runner.invoke(
        app, ["publish", ready.run_id, "--as", "someone", "--store", str(ready.store.root)]
    )
    assert result.exit_code == 2


def test_status_and_report_through_the_command_show_the_url(
    through_the_command: Published,
) -> None:
    ready = through_the_command
    url = ready.go()
    for name in ("status", "report"):
        result = ready.command(name, ready.run_id)
        assert result.exit_code == 0, result.output
        assert url in result.output
    again = ready.command("publish", ready.run_id, "--remote", str(ready.remote))
    assert again.exit_code == 0
    assert url in again.output
    assert len(ready.pulls.opened) == 1


def test_a_missing_target_branch_is_refused_before_the_push(
    through_the_command: Published, tmp_path: Path
) -> None:
    ready = through_the_command
    bare = tmp_path / "empty.git"
    _git(tmp_path, "init", "--quiet", "--bare", str(bare))
    result = ready.command("publish", ready.run_id, "--remote", str(bare))
    assert result.exit_code == 1
    assert "no branch main" in result.output
    assert _git(bare, "for-each-ref") == ""
    assert not ready.pulls.opened
    assert ready.run().state is RunState.PUBLISHING


def test_an_unknown_run_exits_with_two(tmp_path: Path) -> None:
    result = runner.invoke(app, ["publish", "abcd1234", "--store", str(tmp_path)])
    assert result.exit_code == 2
    assert "no run abcd1234" in result.output


@pytest.mark.parametrize("identity", ["app", "owner"])
def test_a_finished_run_prints_its_url_without_the_app_or_the_cli(
    through_the_command: Published,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    identity: str,
) -> None:
    ready = through_the_command
    url = ready.go()
    refs = _git(ready.remote, "for-each-ref")
    opened = list(ready.pulls.opened)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a finished run reached the pull request API")

    monkeypatch.setattr(ready.pulls, "find", forbidden)
    monkeypatch.setattr(ready.pulls, "open", forbidden)
    monkeypatch.delenv("RELAY_GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("RELAY_GITHUB_APP_KEY_FILE", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    away = ready.remote.with_name("remote-away.git")
    ready.remote.rename(away)
    try:
        result = runner.invoke(
            app,
            [
                "publish",
                ready.run_id,
                "--as",
                identity,
                "--remote",
                str(ready.remote),
                "--store",
                str(ready.store.root),
            ],
        )
    finally:
        away.rename(ready.remote)
        monkeypatch.undo()
    assert result.exit_code == 0, result.output
    assert result.output == f"{ready.branch}  {url}\n"
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    assert _git(ready.remote, "for-each-ref") == refs
    assert ready.pulls.opened == opened

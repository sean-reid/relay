import base64
import copy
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
from pydantic import ValidationError
from slice_support import OWNER, scripted, submit_local_slice
from typer.testing import CliRunner

import relay_cli.main as cli
import relay_publish.requested as requested
from bundle_fixture import built, file_evidence, seam
from relay_cli.main import app
from relay_controller.local import carry
from relay_domain.conventional import ChangeType
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.publish import (
    PublishError,
    PullState,
    branch_name,
    default_remote,
    publish,
    push_environment,
)
from relay_publish.pulltext import body as pull_body
from relay_publish.pulltext import title as pull_title
from relay_store.local import CANDIDATE_FILE, RUN_RECORD_FILE, LocalStore
from relay_store.report import render, status
from relay_store.summary import summarise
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
        repo.git("remote", "add", "origin", "git@github.com:OWNER/REPO.git")
        repo.write("README.md", "# demo\n")
        repo.write("src/api.txt", "nothing yet\n")
        repo.commit("initial")
        store = LocalStore(root / "store")
        run_id = submit_local_slice(repo, store)
        ticks = iter(range(100_000))
        run = carry(
            *seam(store), run_id, scripted(), lambda: START + timedelta(seconds=next(ticks))
        )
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
            *seam(store or self.store),
            self.run_id,
            self.pulls,
            OWNER,
            NOW,
            str(self.remote),
            token,
            evidence=file_evidence(store or self.store),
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
    assert pull.title == f"feat: 3 tasks from run {ready.run_id[:8]}"
    assert "<summary>Run record</summary>" in pull.body
    assert url == pull.url
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    last = ready.store.events(ready.run_id)[-1]
    assert (last.new_state, last.evidence, last.actor) == ("completed_with_pr", (url,), OWNER)


def test_publishing_clears_the_ready_to_publish_blocker(ready: Published) -> None:
    before = ready.store.summaries([ready.run_id])[ready.run_id]
    assert before.blocker is not None
    assert "publish" in before.blocker
    ready.go()
    after = ready.store.summaries([ready.run_id])[ready.run_id]
    assert after.blocker is None
    assert after == summarise(ready.store, file_evidence(ready.store), ready.run_id)


def test_a_summary_that_cannot_be_saved_is_reported_and_the_publish_still_lands(
    ready: Published, capsys: pytest.CaptureFixture[str]
) -> None:
    class Refusing(LocalStore):
        def save_summary(self, summary: Any) -> None:
            raise OSError("the disk at /private/place went away")

    url = ready.go(Refusing(ready.store.root))
    assert ready.run().state is RunState.COMPLETED_WITH_PR
    assert ready.pulls.opened[0].url == url
    printed = capsys.readouterr().err
    assert f"run {ready.run_id}: the summary was not saved (OSError)" in printed
    assert "private" not in printed


def test_the_report_and_status_show_the_pull_request(ready: Published) -> None:
    url = ready.go()
    data = built(ready.store, ready.run_id)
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
        publish(
            *seam(store),
            run_id,
            pulls,
            OWNER,
            NOW,
            str(tmp_path / "nowhere.git"),
            evidence=file_evidence(store),
        )
    assert not pulls.opened
    result = runner.invoke(app, ["publish", run_id, "--as", "owner", "--store", str(store.root)])
    assert result.exit_code == 1
    assert "queued" in result.output


def test_a_candidate_with_the_sources_tree_is_refused_before_anything_is_pushed(
    ready: Published,
) -> None:
    run = ready.run()
    candidate = ready.store.candidate(ready.run_id)
    assert candidate is not None
    repo = ready.store.scratch.workspace(ready.run_id) / "repo.git"
    tree = _git(repo, "rev-parse", f"{run.source_commit}^{{tree}}")
    emptied = _git(repo, "commit-tree", tree, "-p", candidate.head, "-m", "empty")
    ready.store.save_candidate(candidate.model_copy(update={"head": emptied}))
    with pytest.raises(PublishError, match=r"changed nothing against .*no pull request was opened"):
        ready.go()
    assert ready.remote_branch() == ""
    assert not ready.pulls.opened
    assert ready.run().state is RunState.PUBLISHING


def test_a_source_commit_missing_from_the_workspace_is_refused_before_anything_is_pushed(
    ready: Published,
) -> None:
    record = ready.store.root / "runs" / ready.run_id / RUN_RECORD_FILE
    source = ready.run().source_commit
    record.write_text(record.read_text().replace(source, "2" * 40))
    with pytest.raises(PublishError, match=r"does not hold the source commit " + "2" * 40):
        ready.go()
    assert ready.remote_branch() == ""
    assert not ready.pulls.opened
    assert ready.run().state is RunState.PUBLISHING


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

    workspace = ready.store.scratch.workspace(ready.run_id) / "repo.git"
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
    workspace = ready.store.scratch.workspace(ready.run_id) / "repo.git"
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

    monkeypatch.setattr(requested, "publish_run", explode)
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


def test_the_pull_request_body_leads_with_what_changed_and_folds_the_record(
    ready: Published,
) -> None:
    ready.go()
    (pull,) = ready.pulls.opened
    text = pull.body
    order = [
        "## What changed",
        "## Checks",
        "- combined, ",
        "## Cost",
        "<details>",
        "<summary>Run record</summary>\n\n# Run " + ready.run_id,
        "\n\n</details>",
    ]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    assert not text.startswith("# Run")
    for task_id, goal in {
        "api": "Add the reach function to the API notes\\.",
        "cli": "Add the command\\-line entry notes\\.",
        "guide": "Describe the API and the command line together\\.",
    }.items():
        assert f"**{task_id}**" in text
        assert f"Goal: {goal}\n" in text


def test_the_published_body_shows_the_state_the_run_reaches(ready: Published) -> None:
    ready.go()
    (pull,) = ready.pulls.opened
    assert "- State: completed_with_pr\n" in pull.body
    assert "- State: publishing" not in pull.body
    stored = render(built(ready.store, ready.run_id))
    assert "- State: completed_with_pr (version" in stored


def test_a_report_on_a_publishing_run_still_says_publishing(ready: Published) -> None:
    data = built(ready.store, ready.run_id)
    assert "- State: publishing (version" in render(data)
    assert "state      publishing (version" in status(data)
    assert "- State: completed_with_pr\n" in render(data, RunState.COMPLETED_WITH_PR)


def test_the_note_about_a_moved_target_comes_first(ready: Published) -> None:
    ready.repo.write("moved.txt", "the target moved\n")
    moved = ready.repo.commit("move the target")
    _git(ready.repo.root, "push", "--quiet", str(ready.remote), f"{moved}:refs/heads/main")
    ready.go()
    (pull,) = ready.pulls.opened
    assert pull.body.startswith("`main` has moved from ")
    assert pull.body.index("## What changed") > 0


def _single(ready: Published, summary: str, **result: Any) -> tuple[Any, Any]:
    data = copy.deepcopy(built(ready.store, ready.run_id))
    tasks = ready.store.manifest(ready.run().input_revision).tasks[:1]
    data["tasks"][0]["attempts"][0]["result"] |= {"summary": summary, **result}
    data["tasks"] = data["tasks"][:1]
    data["candidate"]["integrated"] = data["candidate"]["integrated"][:1]
    return data, tasks


def _entry_of(text: str) -> str:
    return text.split("**", 2)[2].split("Goal:")[0].strip()


def test_a_single_task_title_comes_from_the_accepted_summary(ready: Published) -> None:
    data, tasks = _single(ready, "Add the reach notes.\nMore detail.")
    assert pull_title(data, tasks) == "feat: add the reach notes"


def test_the_workers_subject_leads_the_title_and_the_summary_stays_in_the_body(
    ready: Published,
) -> None:
    data, tasks = _single(
        ready, "Added the reach notes to the API page.", subject="add reach notes"
    )
    assert pull_title(data, tasks) == "feat: add reach notes"
    assert _entry_of(pull_body(data, tasks, "")) == "Added the reach notes to the API page\\."


@pytest.mark.parametrize(
    ("summary", "shown"),
    [
        (
            "See [x](http://e.invalid) and www.e.invalid",
            "See \\[x\\]\\(http\\:\\/\\/e\\.invalid\\) and www\\.e\\.invalid",
        ),
        ("Fix \\#12 and #13 for @someone", "Fix \\\\\\#12 and \\#13 for \\@someone"),
        ("Done </details> now", "Done \\<\\/details\\> now"),
        ("# Heading\n```py\nx\n```", "\\# Heading \\`\\`\\`py x \\`\\`\\`"),
        ("owner/repo#1 and GH-7 and :smile:", "owner\\/repo\\#1 and GH\\-7 and \\:smile\\:"),
    ],
)
def test_worker_text_in_the_body_is_escaped_exactly(
    ready: Published, summary: str, shown: str
) -> None:
    data, tasks = _single(ready, summary)
    assert _entry_of(pull_body(data, tasks, "")) == shown


def test_text_in_the_run_record_cannot_close_the_block_or_link(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    data["tasks"][0]["attempts"][0]["detail"] = "</details> see #12 @name"
    data["events"][0]["rationale"] = "[x](http://e.invalid)"
    data["candidate"]["checks"][0]["detail"] = "www.e.invalid"
    text = pull_body(data, tasks, "")
    assert text.count("</details>") == 1
    assert "\\<\\/details\\> see \\#12 \\@name" in text
    assert "\\[x\\]\\(http\\:\\/\\/e\\.invalid\\)" in text
    assert "(www\\.e\\.invalid)" in text
    assert "</details> see #12" in render(data)


def test_a_refused_summary_is_not_shown_and_the_title_falls_back(ready: Published) -> None:
    data, tasks = _single(ready, "Add notes.\nDone with Claude")
    text = pull_body(data, tasks, "")
    assert "Claude" not in pull_title(data, tasks) + text.split("<details>")[0]
    assert _entry_of(text) == "The worker's summary was not used."
    assert pull_title(data, tasks) == f"feat: {_lowered(tasks[0].goal)}"
    assert "The title comes from the task goal." in text


def _lowered(goal: str) -> str:
    return goal.rstrip(".")[:1].lower() + goal.rstrip(".")[1:]


def test_a_replaced_subject_is_said_in_the_entry(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    data["tasks"][0]["attempts"][0]["evidence"] = {"subject_replaced": True}
    assert _entry_of(pull_body(data, tasks, "")) == "Fine\\. The commit subject was replaced."


def test_a_task_with_no_accepted_attempt_says_so(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    data["candidate"]["integrated"] = []
    text = pull_body(data, tasks, "")
    assert _entry_of(text) == "No accepted attempt."
    assert f"- {tasks[0].id}: no accepted attempt" in text
    assert pull_title(data, tasks) == f"feat: {_lowered(tasks[0].goal)}"


def test_a_run_with_no_candidate_still_has_a_page(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    data["candidate"] = None
    text = pull_body(data, tasks, "")
    assert _entry_of(text) == "No accepted attempt."
    assert "- combined," not in text
    assert text.index("## Cost") < text.index("<details>")


def test_an_attempt_with_no_result_or_evidence_still_has_a_page(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    attempt = data["tasks"][0]["attempts"][0]
    attempt["result"], attempt["evidence"] = None, None
    text = pull_body(data, tasks, "")
    assert _entry_of(text) == "The worker's summary was not used."
    assert f"- {tasks[0].id}: no model recorded" in text


def test_a_task_never_attempted_still_has_a_page(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    data["tasks"][0]["attempts"] = []
    data["candidate"]["integrated"] = []
    text = pull_body(data, tasks, "")
    assert _entry_of(text) == "No accepted attempt."
    assert pull_title(data, tasks) == f"feat: {_lowered(tasks[0].goal)}"


def test_a_run_of_one_type_titles_with_it(ready: Published) -> None:
    data = copy.deepcopy(built(ready.store, ready.run_id))
    tasks = [
        task.model_copy(update={"change_type": ChangeType.DOCS})
        for task in ready.store.manifest(ready.run().input_revision).tasks
    ]
    assert pull_title(data, tasks) == f"docs: 3 tasks from run {ready.run_id[:8]}"


def _refs(remote: Path) -> set[str]:
    return set(_git(remote, "for-each-ref", "--format=%(refname) %(objectname)").splitlines())


def test_publishing_adds_the_run_branch_and_changes_no_other_ref(ready: Published) -> None:
    before = _refs(ready.remote)
    ready.go()
    after = _refs(ready.remote)
    assert before <= after
    assert after - before == {f"refs/heads/relay/run-{ready.run_id[:8]} {ready.head}"}


@pytest.mark.parametrize(
    "run_id",
    [
        "../main",
        "/../main",
        ":refs/heads/main",
        "x:main",
        "a b",
        "a~b^",
        "-f",
        "-abcdefgh",
        "ab/../ma",
        "a*b",
        "short",
        "",
        "abcdefgh\n",
    ],
)
def test_the_model_and_branch_name_refuse_an_id_that_is_not_ref_safe(
    ready: Published, run_id: str
) -> None:
    with pytest.raises(PublishError, match="not a run id"):
        branch_name(run_id)
    record = ready.run().model_dump(mode="json") | {"run_id": run_id}
    with pytest.raises(ValidationError, match="run_id"):
        RunRecord.model_validate(record)


def test_a_uuid_run_id_names_its_branch(ready: Published) -> None:
    assert branch_name(ready.run_id) == f"relay/run-{ready.run_id[:8]}"
    assert branch_name("0123abcd-0000-4000-8000-000000000000") == "relay/run-0123abcd"


def test_a_goal_past_the_cut_ends_in_an_ellipsis(ready: Published) -> None:
    data, tasks = _single(ready, "Fine.")
    long = tasks[0].model_copy(update={"goal": "word " * 200})
    text = pull_body(data, [long], "")
    assert f"Goal: {' '.join(['word'] * 100)}\\.\\.\\.\n" in text


def test_a_refused_name_split_by_a_zero_width_character_is_not_published(
    ready: Published,
) -> None:
    data, tasks = _single(ready, "Ask Cl\u200baude\x07 to retry", subject="add\x07 the\u200b flag")
    assert pull_title(data, tasks) == "feat: add the flag"
    data["tasks"][0]["attempts"][0]["result"]["subject"] = "Cl\u200baude"
    text = pull_body(data, tasks, "")
    assert pull_title(data, tasks) == "feat: add the reach function to the API notes"
    assert _entry_of(text) == "The worker's summary was not used."
    assert "\u200b" not in text.split("<details>")[0]


@pytest.mark.parametrize("name", ["Cl@aude", "Cl:a:ude", "An@thropic"])
@pytest.mark.parametrize("field", ["subject", "summary"])
def test_a_name_assembled_by_the_removals_reaches_neither_title_nor_body(
    ready: Published, name: str, field: str
) -> None:
    extra = {"subject": name} if field == "subject" else {}
    data, tasks = _single(ready, name if field == "summary" else "Added a flag.", **extra)
    if field == "subject":
        assert pull_title(data, tasks) == "feat: added a flag"
    else:
        assert pull_title(data, tasks) == "feat: add the reach function to the API notes"
        assert _entry_of(pull_body(data, tasks, "")) == "The worker's summary was not used."
    page = pull_title(data, tasks) + pull_body(data, tasks, "").split("<details>")[0]
    assert "laude" not in page.lower()
    assert "nthropic" not in page.lower()

import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from memory_pulls import MemoryPulls
from slice_support import Clock, Submit, scripted
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.publish import PublishError, branch_name, publish
from relay_controller.local import carry
from relay_domain.events import Actor, ActorKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_store.report import build, render, status
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
NOW = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
runner = CliRunner()


def _git(directory: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class Published:
    def __init__(self, repo: Repo, store: LocalStore, run: RunRecord, remote: Path) -> None:
        self.repo = repo
        self.store = store
        self.run_id = run.run_id
        self.remote = remote
        self.pulls = MemoryPulls()
        self.branch = branch_name(run.run_id)

    @property
    def head(self) -> str:
        candidate = self.store.candidate(self.run_id)
        assert candidate is not None
        return candidate.head

    def go(self, store: LocalStore | None = None) -> str:
        done = publish(store or self.store, self.run_id, self.pulls, OWNER, NOW, str(self.remote))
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


@pytest.fixture
def ready(
    repo: Repo, store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> Published:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--quiet", "--bare", str(remote))
    repo.git("push", "--quiet", str(remote), "HEAD:refs/heads/main")
    run = carry(store, submit_slice(), scripted(), clock)
    assert run.state is RunState.PUBLISHING
    return Published(repo, store, run, remote)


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
    moved = ready.run()
    assert moved.state is RunState.COMPLETED_WITH_PR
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


def test_a_run_that_is_not_publishing_is_refused(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id = submit_slice()
    pulls = MemoryPulls()
    with pytest.raises(PublishError, match="queued"):
        publish(store, run_id, pulls, OWNER, NOW, str(tmp_path / "nowhere.git"))
    assert not pulls.opened
    result = runner.invoke(app, ["publish", run_id, "--store", str(store.root)])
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


def test_the_command_prints_the_url_of_a_published_run(ready: Published) -> None:
    url = ready.go()
    result = runner.invoke(app, ["publish", ready.run_id, "--store", str(ready.store.root)])
    assert result.exit_code == 0, result.output
    assert url in result.output

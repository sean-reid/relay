"""Publish a finished run: push its branch and open its pull request as the owner."""

import json
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from relay_domain.events import Actor
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store import report as reports
from relay_store.gitio import git
from relay_store.local import LocalStore

WORKSPACE_REPOSITORY = "repo.git"


class PublishError(Exception):
    pass


class PullState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


@dataclass(frozen=True)
class Found:
    url: str
    state: PullState


class PullRequests(Protocol):
    def find(self, repository: str, head: str, base: str) -> Found | None:
        """The pull request from `head` into `base` in any state, an open one first."""
        ...

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        """Open a pull request and return its URL."""
        ...


@dataclass(frozen=True)
class Published:
    url: str
    branch: str


class GitHubCli:
    """Pull requests through `gh`, signed in as whoever runs this."""

    def find(self, repository: str, head: str, base: str) -> Found | None:
        done = _gh(
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            head,
            "--base",
            base,
            "--state",
            "all",
            "--json",
            "url,state",
        )
        try:
            found = json.loads(done)
        except ValueError:
            raise PublishError(
                f"gh pr list printed something other than JSON: {done[:200]}"
            ) from None
        pulls = [Found(str(item["url"]), PullState(str(item["state"]).lower())) for item in found]
        pulls.sort(key=lambda pull: pull.state is not PullState.OPEN)
        return pulls[0] if pulls else None

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        with tempfile.TemporaryDirectory(prefix="relay-pr-") as directory:
            path = Path(directory) / "body.md"
            path.write_text(body, encoding="utf-8")
            done = _gh(
                "pr",
                "create",
                "--repo",
                repository,
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body-file",
                str(path),
            )
        lines = done.split()
        if not lines or not lines[-1].startswith("http"):
            raise PublishError(f"gh pr create did not print a URL: {done[:200]}")
        return lines[-1]


def branch_name(run_id: str) -> str:
    return f"relay/run-{run_id[:8]}"


def default_remote(repository: str) -> str:
    return f"git@github.com:{repository}.git"


def title(run: RunRecord, tasks: int) -> str:
    noun = "task" if tasks == 1 else "tasks"
    return f"{run.project_id}: {tasks} {noun} from run {run.run_id[:8]}"


def publish(
    store: LocalStore,
    reference: str,
    pulls: PullRequests,
    actor: Actor,
    now: datetime,
    remote: str | None = None,
) -> Published:
    """Push the run's candidate, open or reuse its pull request, and record it on the run.

    Each step looks for its own result first, so a call after an interruption finishes only
    what is left.
    """
    if remote is not None and remote.startswith("-"):
        raise PublishError(f"{remote} is not a remote; it starts with a dash")
    run = store.run(reference)
    branch = branch_name(run.run_id)
    if run.state is RunState.COMPLETED_WITH_PR:
        url = reports.pull_request(store.events(run.run_id))
        if url is None:
            raise PublishError(f"run {run.run_id} completed without recording a pull request")
        return Published(url, branch)
    if run.state is not RunState.PUBLISHING:
        raise PublishError(f"run {run.run_id} is {run.state.value}; only a publishing run can go")

    candidate = store.candidate(run.run_id)
    if candidate is None:
        raise PublishError(f"run {run.run_id} has no candidate")
    repo = store.workspace(run.run_id) / WORKSPACE_REPOSITORY
    if not _has_commit(repo, candidate.head):
        raise PublishError(f"{repo} does not hold the candidate {candidate.head}")

    where = _located(remote or default_remote(run.repository))
    found = pulls.find(run.repository, branch, run.target_branch)
    if found is not None and found.state is PullState.CLOSED:
        raise PublishError(
            f"{found.url} was closed without merging; the owner closed it, so nothing was opened"
        )
    rationale = f"published as {branch}"
    if found is not None and found.state is PullState.MERGED:
        url = found.url
        rationale = f"{found.url} was merged before publishing finished"
    else:
        body = "" if found else _body(store, run, _target_head(repo, where, run))
        _push(repo, where, candidate.head, branch)
        url = (
            found.url
            if found
            else pulls.open(
                run.repository, branch, run.target_branch, title(run, _count(store, run)), body
            )
        )
    store.advance(
        run,
        RunState.COMPLETED_WITH_PR,
        actor=actor,
        at=now,
        rationale=rationale,
        evidence=(url,),
    )
    return Published(url, branch)


def _target_head(repo: Path, remote: str, run: RunRecord) -> str:
    head = _remote_head(repo, remote, f"refs/heads/{run.target_branch}")
    if head is None:
        raise PublishError(f"{remote} has no branch {run.target_branch}")
    return head


def _located(remote: str) -> str:
    """A remote that is a local path, made absolute against the caller's directory."""
    path = Path(remote)
    return str(path.resolve()) if path.exists() else remote


def _count(store: LocalStore, run: RunRecord) -> int:
    return len(store.manifest(run.input_revision).tasks)


def _body(store: LocalStore, run: RunRecord, target_head: str) -> str:
    text = reports.render(reports.build(store, run.run_id))
    if target_head == run.source_commit:
        return text
    note = (
        f"`{run.target_branch}` has moved from `{run.source_commit[:12]}` to "
        f"`{target_head[:12]}` since this run started. The combined checks ran on the old base.\n\n"
    )
    return note + text


def _has_commit(repo: Path, commit: str) -> bool:
    return git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode == 0


def _remote_head(repo: Path, remote: str, ref: str) -> str | None:
    done = _plain_git(repo, "ls-remote", "--", remote, ref)
    for line in done.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            return sha
    return None


def _push(repo: Path, remote: str, head: str, branch: str) -> None:
    """Push without force; a branch already at the commit is left alone."""
    ref = f"refs/heads/{branch}"
    existing = _remote_head(repo, remote, ref)
    if existing == head:
        return
    if existing is not None:
        raise PublishError(
            f"{remote} already has {branch} at {existing}, not the run's {head}; nothing was pushed"
        )
    _plain_git(repo, "push", "--quiet", "--", remote, f"{head}:{ref}")


def _plain_git(repo: Path, *args: str) -> str:
    """Git as the caller runs it: the caller's environment, configuration, and credentials."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise PublishError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def _gh(*args: str) -> str:
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise PublishError("the GitHub CLI (gh) is not installed") from None
    if done.returncode != 0:
        raise PublishError(f"gh {args[0]} {args[1]} failed: {done.stderr.strip()}")
    return done.stdout

"""Publish a finished run: push its branch and open its pull request."""

import base64
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from relay_domain.control import Wanted
from relay_domain.events import Actor, StaleVersionError
from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.publishing import late_problem
from relay_domain.runs import RunRecord
from relay_domain.stacking import run_prefix
from relay_domain.states import RunState, is_terminal
from relay_publish import checkevidence, pulltext
from relay_publish.refusals import refused_push
from relay_store import report as reports
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError
from relay_store.evidence import EvidenceStore
from relay_store.gitio import git
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_store.summary import refresh

WORKSPACE_REPOSITORY = "repo.git"
MILESTONES_REFUSED = (
    "this run has milestones and lands in steps; publishing it as one pull request is refused"
)


class PublishError(Exception):
    pass


class OpenedLateError(PublishError):
    """The pull request is open, but the run ended before it could be recorded."""


class RefusedError(PublishError):
    """A refusal that waiting does not change; the owner or the repository has to."""


class PullState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


@dataclass(frozen=True)
class Found:
    """A pull request. Only the url, state and head commit take part in comparisons."""

    url: str
    state: PullState
    head: str
    number: int = field(default=0, compare=False)
    base: str = field(default="", compare=False)
    head_ref: str = field(default="", compare=False)
    title: str = field(default="", compare=False)
    body: str = field(default="", compare=False)
    merged: bool = field(default=False, compare=False)
    merged_at: str | None = field(default=None, compare=False)
    merge_commit_sha: str | None = field(default=None, compare=False)


_RANK = {PullState.OPEN: 0, PullState.MERGED: 1, PullState.CLOSED: 2}


def ranked(pulls: Iterable[Found]) -> tuple[Found, ...]:
    """Open pull requests first, then merged, then closed, whatever order they arrived in."""
    return tuple(sorted(pulls, key=lambda pull: _RANK[pull.state]))


class PullRequests(Protocol):
    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        """Every pull request from branch `head` into `base`, ranked by `ranked`."""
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

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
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
            "url,state,headRefOid",
        )
        return parse_pulls(done)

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


def parse_pulls(listing: str) -> tuple[Found, ...]:
    """The pull requests in the JSON `gh pr list --json url,state,headRefOid` prints."""
    try:
        items = json.loads(listing)
        if not isinstance(items, list):
            raise TypeError("a list was expected")
        return ranked(
            Found(str(item["url"]), PullState(str(item["state"]).lower()), str(item["headRefOid"]))
            for item in items
        )
    except (ValueError, KeyError, TypeError):
        raise PublishError(f"gh pr list printed something unexpected: {listing[:200]}") from None


def branch_name(run_id: str) -> str:
    if not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise PublishError(f"{run_id!r} is not a run id, so it names no branch")
    return run_prefix(run_id)


GITHUB_URL = "https://github.com/"


def default_remote(repository: str, app: bool = False) -> str:
    if app:
        return f"https://github.com/{repository}.git"
    return f"git@github.com:{repository}.git"


def refuse_option_like(remote: str | None) -> None:
    if remote is not None and remote.startswith("-"):
        raise PublishError(f"{remote} is not a remote; it starts with a dash")


def push_environment(token: str, home: Path, scope: str = GITHUB_URL) -> dict[str, str]:
    """The only environment an App push runs in: no personal credential, config, or url rewrite."""
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": f"http.{scope}.extraheader",
        "GIT_CONFIG_VALUE_1": f"Authorization: Basic {credentials}",
    }


@contextlib.contextmanager
def _git_environment(token: str | None) -> Iterator[dict[str, str] | None]:
    if token is None:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="relay-push-") as home:
        yield push_environment(token, Path(home))


def refuse_foreign_remote(remote: str) -> None:
    """With the App's token, only GitHub over HTTPS or a local path may receive a push."""
    if remote.startswith(GITHUB_URL) or Path(remote).is_absolute():
        return
    raise RefusedError(
        f"the remote is neither {GITHUB_URL}... nor a local path; "
        "the App's token goes only to GitHub, so nothing was pushed"
    )


def _secrets(env: Mapping[str, str] | None) -> tuple[str, ...]:
    """The credential in an App push environment, in each form git could echo it."""
    header = (env or {}).get("GIT_CONFIG_VALUE_1", "")
    encoded = header.removeprefix("Authorization: Basic ")
    try:
        token = base64.b64decode(encoded).decode().partition(":")[2]
    except ValueError:
        token = ""
    return tuple(secret for secret in (header, encoded, token) if secret)


def publish(
    records: Records,
    inputs: Inputs,
    scratch: Scratch,
    run_id: str,
    pulls: PullRequests,
    actor: Actor,
    now: datetime,
    remote: str | None = None,
    token: str | Callable[[], str] | None = None,
    *,
    evidence: EvidenceStore,
    note: str = "",
    control: ControlRecords | None = None,
) -> Published:
    """Push the run's candidate, open or reuse its pull request, and record it on the run.

    With a `token`, or a function that mints one once the run has passed its checks, git runs
    in `push_environment` and the remote defaults to HTTPS; without one it runs as the caller.

    Each step looks for its own result first, so a call after an interruption finishes only
    what is left. A `note` is added to the rationale of the move. With `control`, a run the owner
    asked to cancel, or one that moved since it was read, gets no push and no pull request.
    """
    refuse_option_like(remote)
    run = records.run(run_id)
    branch = branch_name(run.run_id)
    if run.state is RunState.COMPLETED_WITH_PR:
        url = reports.pull_request(records.events(run.run_id))
        if url is None:
            raise PublishError(f"run {run.run_id} completed without recording a pull request")
        return Published(url, branch)
    if run.state is not RunState.PUBLISHING:
        raise PublishError(f"run {run.run_id} is {run.state.value}; only a publishing run can go")

    if inputs.manifest(run.input_revision).milestones:
        raise RefusedError(MILESTONES_REFUSED)
    candidate = records.candidate(run.run_id)
    if candidate is None:
        raise RefusedError(f"run {run.run_id} has no combined change")
    repo = scratch.workspace(run.run_id) / WORKSPACE_REPOSITORY
    if not _has_commit(repo, candidate.head):
        raise RefusedError(f"this machine does not hold the combined change {candidate.head}")
    if not _has_commit(repo, run.source_commit):
        raise RefusedError(f"this machine does not hold the source commit {run.source_commit}")
    if _tree(repo, candidate.head) == _tree(repo, run.source_commit):
        raise RefusedError(
            f"run {run.run_id} changed nothing against {run.source_commit}; "
            "no pull request was opened"
        )

    where = located(remote or default_remote(run.repository, token is not None))
    if token is not None:
        refuse_foreign_remote(where)
        secret = token() if callable(token) else token
    else:
        secret = None
    found = pulls.find(run.repository, branch, run.target_branch)
    mine = next((pull for pull in found if pull.head == candidate.head), None)
    taken = next(
        (pull for pull in found if pull.state is PullState.OPEN and pull is not mine), None
    )
    if mine is not None and mine.state is PullState.CLOSED:
        raise RefusedError(
            f"{mine.url} was closed without merging; the owner closed it, so nothing was opened"
        )
    if mine is None and taken is not None:
        raise RefusedError(
            f"{taken.url} is open from {branch} at {taken.head}, not the run's "
            f"{candidate.head}; the branch is taken"
        )
    rationale = f"published as {branch}"
    if mine is not None and mine.state is PullState.MERGED:
        url = mine.url
        rationale = f"{mine.url} was merged before publishing finished"
    else:
        _unmoved(records, control, run, mine.url if mine else None)
        with _git_environment(secret) as env:
            page = (
                ("", "")
                if mine
                else _page(
                    records,
                    inputs,
                    evidence,
                    run,
                    _target_head(repo, where, run, env),
                    repo,
                    where,
                    env,
                )
            )
            _push(repo, where, candidate.head, branch, env)
        if mine is None:
            _unmoved(records, control, run)
        url = mine.url if mine else pulls.open(run.repository, branch, run.target_branch, *page)
    if note:
        rationale = f"{rationale}; {note}"
    try:
        records.advance(
            run,
            RunState.COMPLETED_WITH_PR,
            actor=actor,
            at=now,
            rationale=rationale,
            evidence=(url,),
        )
    except StaleVersionError:
        if (ended := _ended(records, run)) is not None:
            merged = mine is not None and mine.state is PullState.MERGED
            what = f"the run was {ended.value}"
            raise OpenedLateError(late_problem(url, what, merged)) from None
        raise
    if problem := refresh(records, evidence, run.run_id):
        print(f"run {run.run_id}: the summary was not saved ({problem})", file=sys.stderr)
    return Published(url, branch)


def _ended(records: Records, run: RunRecord) -> RunState | None:
    """The state the run ended in, or None while it can still be recorded."""
    state = records.run(run.run_id).state
    return state if is_terminal(state) and state is not RunState.COMPLETED_WITH_PR else None


def _unmoved(
    records: Records, control: ControlRecords | None, run: RunRecord, open_at: str | None = None
) -> None:
    """Refuse to push or open a pull request for a run that moved, ended or is being cancelled.

    With `open_at`, the address of a pull request already open, a run that ended or is being
    cancelled raises `OpenedLateError` for it, since closing it is the owner's.
    """
    ended = _ended(records, run)
    cancelling = False
    if control is not None:
        try:
            wanted = control.control(run.run_id)
        except DamagedControlError:
            raise PublishError(
                f"The pull request at {open_at} is open, but the owner's request for this run "
                "cannot be read, so it was not recorded"
                if open_at
                else "The owner's request for this run cannot be read, so no pull request was opened"
            ) from None
        cancelling = wanted is not None and wanted.wanted is Wanted.CANCELLED
    if open_at is not None and (ended is not None or cancelling):
        what = f"the run was {ended.value}" if ended else "the owner asked to cancel the run"
        raise OpenedLateError(late_problem(open_at, what))
    if ended is not None:
        raise PublishError(f"run {run.run_id} is {ended.value}; no pull request was opened")
    stored = records.run(run.run_id)
    if stored.version != run.version:
        raise StaleVersionError(run.version, stored.version)
    if cancelling:
        raise RefusedError("the owner asked to cancel this run, so no pull request was opened")


def _target_head(repo: Path, remote: str, run: RunRecord, env: Mapping[str, str] | None) -> str:
    head = _remote_head(repo, remote, f"refs/heads/{run.target_branch}", env)
    if head is None:
        raise PublishError(f"the remote has no branch {run.target_branch}")
    return head


def located(remote: str) -> str:
    """A remote that names a local path, made absolute against the caller's directory."""
    scp = ":" in remote and "/" not in remote.partition(":")[0]
    if "://" in remote or scp:
        return remote
    if "/" in remote or remote.startswith((".", "~")):
        return str(Path(remote).expanduser().resolve())
    return remote


def _page(
    records: Records,
    inputs: Inputs,
    evidence: EvidenceStore,
    run: RunRecord,
    target_head: str,
    repo: Path,
    remote: str,
    env: Mapping[str, str] | None,
) -> tuple[str, str]:
    """The pull request's title and body. GitHub closes issues only for the default branch."""
    data = reports.build(records, inputs, evidence, run.run_id)
    manifest = inputs.manifest(run.input_revision)
    moved = ""
    if target_head != run.source_commit:
        moved = (
            f"`{run.target_branch}` has moved from `{run.source_commit[:12]}` to "
            f"`{target_head[:12]}` since this run started. The combined checks ran on the old base."
        )
    closing = bool(manifest.closes) and run.target_branch == _default_branch(repo, remote, env)
    shown = checkevidence.lines(checkevidence.read(inputs, run.input_revision, manifest))
    return pulltext.title(data, manifest), pulltext.body(data, manifest, moved, closing, shown)


def _has_commit(repo: Path, commit: str) -> bool:
    return git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode == 0


def _tree(repo: Path, commit: str) -> str:
    return git(repo, "rev-parse", f"{commit}^{{tree}}").stdout.decode().strip()


def _default_branch(repo: Path, remote: str, env: Mapping[str, str] | None) -> str | None:
    for line in _plain_git(repo, env, "ls-remote", "--symref", "--", remote, "HEAD").splitlines():
        if line.startswith("ref: refs/heads/"):
            return line.removeprefix("ref: refs/heads/").partition("\t")[0]
    return None


def _remote_head(repo: Path, remote: str, ref: str, env: Mapping[str, str] | None) -> str | None:
    done = _plain_git(repo, env, "ls-remote", "--", remote, ref)
    for line in done.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            return sha
    return None


def _push(repo: Path, remote: str, head: str, branch: str, env: Mapping[str, str] | None) -> None:
    """Push without force; a branch already at the commit is left alone."""
    ref = f"refs/heads/{branch}"
    existing = _remote_head(repo, remote, ref, env)
    if existing == head:
        return
    if existing is not None:
        raise RefusedError(
            f"the remote already has {branch} at {existing}, not the run's {head}; nothing was pushed"
        )
    _plain_git(repo, env, "push", "--quiet", "--", remote, f"{head}:{ref}")


def _plain_git(repo: Path, env: Mapping[str, str] | None, *args: str) -> str:
    """Git in `env`, or as the caller runs it: their environment, configuration, credentials."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env=env
    )
    if done.returncode != 0:
        message = done.stderr.strip()
        for secret in _secrets(env):
            message = message.replace(secret, "[redacted]")
        if args[0] == "push" and (words := refused_push(message)):
            raise RefusedError(words)
        raise PublishError(f"git {args[0]} failed: {message}")
    return done.stdout


def _gh(*args: str) -> str:
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise PublishError("the GitHub CLI (gh) is not installed") from None
    if done.returncode != 0:
        raise PublishError(f"gh {args[0]} {args[1]} failed: {done.stderr.strip()}")
    return done.stdout

"""Which repository a checkout is, from its origin remote, and whether it is the one a handoff names."""

import os
import re
import subprocess
from pathlib import Path

from relay_domain.text import shown
from relay_store.gitio import GitError, git, text

_URL_REMOTE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?:[^/@\s]+@)?[^/@:\s]+(?::\d+)?"
    r"/(?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?/?"
)
_SCP_REMOTE = re.compile(
    r"(?:[^/@:\s]+@)?[^/@:\s]{2,}:(?P<owner>[^/:\s]+)/(?P<name>[^/:\s]+?)(?:\.git)?/?"
)

LS_REMOTE_SECONDS = 20.0
_QUIET = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}
_SSH = "ssh -o BatchMode=yes -o ConnectTimeout=10"


def repository_name(remote: str) -> str | None:
    """OWNER/NAME of a remote written as scheme://host/owner/name or host:owner/name, else None."""
    text_ = remote.strip()
    url = _URL_REMOTE.fullmatch(text_)
    if url is not None and url.group("scheme").lower() == "file":
        return None
    found = url or _SCP_REMOTE.fullmatch(text_)
    return f"{found.group('owner')}/{found.group('name')}" if found else None


def origin_url(repo: Path) -> str | None:
    found = git(repo, "remote", "get-url", "origin", check=False)
    return found.stdout.decode(errors="replace").strip() if found.returncode == 0 else None


def repository_problems(repo: Path, recorded: str) -> list[str]:
    """Why `repo` is not the top of a checkout of `recorded`, as one problem, or none."""
    named, flag = shown(str(repo)), f"pass --repo with a checkout of {shown(recorded)}"
    try:
        top = Path(text(repo, "rev-parse", "--show-toplevel")).resolve()
    except GitError:
        return [f"--repo {named} is not a git work tree; {flag}"]
    if top != repo.resolve():
        return [
            f"--repo {named} is not the top of a git work tree (that is {shown(str(top))}); {flag}"
        ]
    remote = origin_url(repo)
    if remote is None:
        return [f"--repo {named} has no origin remote, so it cannot be {shown(recorded)}; {flag}"]
    found = repository_name(remote)
    if found is None:
        return [f"--repo {named} has an origin that is not an owner/name remote; {flag}"]
    if found.casefold() != recorded.casefold():
        return [
            f"--repo {named} is a checkout of {shown(found)}, "
            f"but run.yaml names {shown(recorded)}; {flag}"
        ]
    return []


def _unchecked(branch: str, reason: str) -> tuple[list[str], list[str]]:
    return [], [
        f"could not check that target branch {shown(branch)} is on origin ({reason}); "
        "the run's pull request needs it there"
    ]


def branch_findings(repo: Path, branch: str) -> tuple[list[str], list[str]]:
    """(problems, warnings) about `branch` on origin: a missing one is a problem, an unreadable origin a warning."""
    ref = f"refs/heads/{branch}"
    env = _QUIET if "GIT_SSH_COMMAND" in os.environ else _QUIET | {"GIT_SSH_COMMAND": _SSH}
    try:
        found = git(
            repo, "ls-remote", "origin", "--", ref, check=False, env=env, timeout=LS_REMOTE_SECONDS
        )
    except subprocess.TimeoutExpired:
        return _unchecked(branch, f"no answer in {LS_REMOTE_SECONDS:g} seconds")
    if found.returncode != 0:
        lines = found.stderr.decode(errors="replace").strip().splitlines()
        return _unchecked(branch, shown(lines[-1]) if lines else f"exit {found.returncode}")
    listed = (line.split("\t")[-1] for line in found.stdout.decode(errors="replace").splitlines())
    if ref in listed:
        return [], []
    return [
        f"target branch {shown(branch)} is not on origin, so the run's pull request "
        "would have nowhere to go"
    ], []

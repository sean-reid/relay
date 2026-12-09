"""Where a commit sits against the checkout's own history."""

import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from relay_cloud.aws import without_aws

SAME, NEWER, OLDER, DIVERGED, UNKNOWN = "same", "newer", "older", "diverged", "unknown"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
SECONDS = 60


def _git(root: Path, env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=SECONDS,
        check=False,
        env=without_aws(env),
    )


def _resolve(root: Path, env: Mapping[str, str], name: str) -> str | None:
    if not NAME.match(name):
        return None
    done = _git(root, env, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    found = done.stdout.strip()
    return found if done.returncode == 0 and found else None


def relation(root: Path, env: Mapping[str, str], installed: str, head: str) -> str:
    """How `head` stands against `installed`: the same commit, newer (it contains the installed
    one), older (the installed one contains it), on another line, or unknown because the
    checkout does not have the installed commit."""
    try:
        have = _resolve(root, env, installed)
        if have is None:
            return UNKNOWN
        if have == head:
            return SAME
        if _git(root, env, "merge-base", "--is-ancestor", have, head).returncode == 0:
            return NEWER
        if _git(root, env, "merge-base", "--is-ancestor", head, have).returncode == 0:
            return OLDER
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    return DIVERGED


def is_shallow(root: Path, env: Mapping[str, str]) -> bool:
    """Whether the checkout holds only part of the history, so a commit may be missing from it."""
    try:
        done = _git(root, env, "rev-parse", "--is-shallow-repository")
    except (OSError, subprocess.SubprocessError):
        return False
    return done.stdout.strip() == "true"

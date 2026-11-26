"""Running git against the owner's checkout without disturbing it."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path


class GitError(Exception):
    pass


def git(
    repo: Path, *args: str, env: Mapping[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    full_env = os.environ | {"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"} | dict(env or {})
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, env=full_env, check=False
    )
    if check and result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return result


def text(repo: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    return git(repo, *args, env=env).stdout.decode().strip()


def nul_separated(repo: Path, *args: str) -> list[str]:
    return [part.decode() for part in git(repo, *args).stdout.split(b"\0") if part]

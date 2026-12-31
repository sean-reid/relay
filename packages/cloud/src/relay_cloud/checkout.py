"""The relay checkout the command runs from: the infra and the scripts it drives live in it."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from relay_cloud.aws import without_aws
from relay_cloud.errors import CloudError
from relay_domain.commandline import in_checkout

MARKERS = (
    "infra/platform/versions.tf",
    "infra/relay/versions.tf",
    "infra/bootstrap/versions.tf",
    "scripts/package-api.sh",
)


def find() -> Path:
    root = Path(__file__).resolve().parents[4]
    if not all((root / marker).is_file() for marker in MARKERS):
        raise CloudError(
            "The cloud commands need a relay checkout for now: clone "
            f"https://github.com/sean-reid/relay, run `uv sync` in it and start with `{in_checkout('cloud up')}`."
        )
    return root


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    return without_aws(os.environ if env is None else env)


def require_clean(root: Path, env: Mapping[str, str] | None = None) -> None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env=_env(env),
        )
    except (OSError, subprocess.SubprocessError):
        raise CloudError(
            f"{root} is not a git checkout I can read. Clone the repository and run me from there."
        ) from None
    if done.stdout.strip():
        raise CloudError(
            f"{root} has uncommitted changes to tracked files, so what I build would not be a "
            "release anyone can name. Commit or discard them and run me again."
        )


def tracked(root: Path, relative: str, env: Mapping[str, str] | None = None) -> list[Path]:
    """The files git tracks under a directory, as paths from the root."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", relative],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env=_env(env),
        )
    except (OSError, subprocess.SubprocessError):
        raise CloudError(f"I couldn't list the files git tracks in {root}.") from None
    return [Path(name) for name in done.stdout.split("\0") if name]

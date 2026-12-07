"""The relay checkout the command runs from: the infra and the scripts it drives live in it."""

import subprocess
from pathlib import Path

from relay_cloud.errors import CloudError

MARKERS = ("infra/platform/versions.tf", "infra/bootstrap/versions.tf", "scripts/package-api.sh")


def find() -> Path:
    root = Path(__file__).resolve().parents[4]
    if not all((root / marker).is_file() for marker in MARKERS):
        raise CloudError(
            "I only run from a relay checkout, with its infra and scripts beside me. "
            "Clone the repository, run `uv sync`, and start me with `uv run relay-cloud up`."
        )
    return root


def require_clean(root: Path) -> None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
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

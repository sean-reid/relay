"""A real git commit of some files, read through the real CommitSource, for the tests that ask an
ecosystem about paths."""

import atexit
import hashlib
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.deps_source import CommitSource
from relay_controller.workspace import Workspace

ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
}
IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
_ROOT = Path(tempfile.mkdtemp(prefix="relay-commits-"))
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
_made: dict[str, CommitSource] = {}


def _git(repo: Path, *argv: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *argv], check=True, env=ENV, capture_output=True, text=True
    )
    return done.stdout.strip()


def commit_source(files: Mapping[str, bytes], directories: tuple[str, ...] = ()) -> CommitSource:
    """A bare copy of a commit that holds `files` and a file in each of `directories`, read
    the way a run reads its pinned source commit."""
    everything = {**{f"{d}/modules.txt": b"# x\n" for d in directories}, **files}
    key = hashlib.sha256(repr(sorted(everything.items())).encode()).hexdigest()
    if key in _made:
        return _made[key]
    repo = _ROOT / key / "repo"
    repo.mkdir(parents=True)
    for name, data in everything.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, *IDENTITY, "commit", "-qm", "x", "--allow-empty")
    head = _git(repo, "rev-parse", "HEAD")
    bundle = _ROOT / key / "b.bundle"
    _git(repo, "bundle", "create", str(bundle), "--all")
    workspace = Workspace(_ROOT / key / "work", datetime.now(UTC))
    workspace.import_bundle(bundle, head)
    _made[key] = CommitSource(workspace, head)
    return _made[key]

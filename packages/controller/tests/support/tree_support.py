import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.workspace import Workspace
from repo_fixture import Repo

Entry = tuple[str, bytes]
FILE = "100644"
EXECUTABLE = "100755"
SYMLINK = "120000"
GITLINK = "160000"


def commit_tree(repo: Repo, files: dict[str, Entry], parent: str | None = None) -> str:
    """A commit holding exactly `files`, named byte for byte whatever the filesystem allows."""
    with tempfile.TemporaryDirectory() as scratch:
        env = os.environ | {"GIT_INDEX_FILE": os.path.join(scratch, "index")}

        def run(*args: str, stdin: bytes | None = None) -> str:
            done = subprocess.run(
                ["git", "-C", str(repo.root), "-c", "core.precomposeunicode=false", *args],
                input=stdin,
                capture_output=True,
                check=True,
                env=env,
            )
            return done.stdout.decode().strip()

        for path, (mode, content) in files.items():
            sha = (
                "1" * 40 if mode == GITLINK else run("hash-object", "-w", "--stdin", stdin=content)
            )
            run("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
        tree = run("write-tree")
        found = run("commit-tree", tree, "-m", "a change", *(["-p", parent] if parent else []))
        repo.git("update-ref", f"refs/keep/{found}", found)
        return found


def workspace_holding(repo: Repo, root: Path) -> Workspace:
    """A workspace repository that has every commit `commit_tree` made."""
    workspace = Workspace(root, datetime(2026, 11, 25, 12, 0, tzinfo=UTC))
    root.mkdir(parents=True)
    workspace._git(root, "init", "--quiet", "--bare", str(workspace.repo))
    workspace._git(workspace.repo, "fetch", "--quiet", str(repo.root), "+refs/keep/*:refs/keep/*")
    return workspace

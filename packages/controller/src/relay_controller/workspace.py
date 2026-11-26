"""A bare git repository the controller owns, with per-attempt worktrees."""

import io
import re
import shutil
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from relay_store.gitio import GitError, git, text

SOURCE_REFS = "refs/relay/source"
ZERO = "0" * 40
IDENTITY = "relay <relay@localhost.invalid>"
COMMIT_ID = re.compile(r"[0-9a-f]{4,64}")
CLEAN = ("-c", "core.hooksPath=/dev/null")


class WorkspaceError(Exception):
    pass


@dataclass(frozen=True)
class Change:
    path: str
    mode: str
    deleted: bool


class Workspace:
    def __init__(self, root: Path, when: datetime) -> None:
        self.root = root
        self.repo = root / "repo.git"
        stamp = f"{int(when.astimezone(UTC).timestamp())} +0000"
        self._env = {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "0",
            "GIT_AUTHOR_NAME": "relay",
            "GIT_AUTHOR_EMAIL": "relay@localhost.invalid",
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_NAME": "relay",
            "GIT_COMMITTER_EMAIL": "relay@localhost.invalid",
            "GIT_COMMITTER_DATE": stamp,
        }

    def _git(self, repo: Path, *args: str, check: bool = True) -> bytes:
        return git(repo, *CLEAN, *args, env=self._env, check=check).stdout

    def _text(self, repo: Path, *args: str) -> str:
        return text(repo, *CLEAN, *args, env=self._env)

    def import_bundle(self, bundle: Path, commit: str) -> None:
        """Fetch every ref of the bundle into refs/relay/source/ and require `commit`."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.repo / "HEAD").exists():
            self._git(self.root, "init", "--quiet", "--bare", str(self.repo))
        try:
            self._git(self.repo, "fetch", "--quiet", str(bundle), f"+refs/*:{SOURCE_REFS}/*")
        except GitError as error:
            lines = str(error).splitlines()
            raise WorkspaceError(f"cannot read bundle {bundle}: {lines[-1]}") from error
        if not self.has_commit(commit):
            raise WorkspaceError(f"bundle {bundle} does not contain commit {commit}")

    def has_commit(self, commit: str) -> bool:
        if not COMMIT_ID.fullmatch(commit) or not (self.repo / "HEAD").exists():
            return False
        probe = f"{commit}^{{commit}}"
        return (
            git(self.repo, *CLEAN, "cat-file", "-e", probe, env=self._env, check=False).returncode
            == 0
        )

    def _tree(self, name: str) -> Path:
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise WorkspaceError(f"invalid tree name {name!r}")
        tree = self.root / "trees" / name
        self.remove(tree)
        tree.parent.mkdir(parents=True, exist_ok=True)
        return tree

    def checkout(self, commit: str, name: str) -> Path:
        tree = self._tree(name)
        self._git(self.repo, "worktree", "add", "--quiet", "--detach", str(tree), commit)
        return tree

    def export(self, commit: str, name: str) -> Path:
        """The tree of `commit` as plain files, with no repository in or behind it."""
        tree = self._tree(name)
        archive = self._git(self.repo, "archive", "--format=tar", commit)
        tree.mkdir()
        try:
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(tree, filter="tar")
        except (tarfile.TarError, OSError) as error:
            raise GitError(f"cannot export {commit}: {error}") from error
        return tree

    def remove(self, tree: Path) -> None:
        shutil.rmtree(tree, ignore_errors=True)
        if (self.repo / "HEAD").exists():
            self._git(self.repo, "worktree", "prune")

    def commit_all(self, tree: Path, message: str) -> str:
        self._git(tree, "add", "--all")
        self._git(tree, "commit", "--quiet", "--allow-empty", "--message", message)
        return self._text(tree, "rev-parse", "HEAD")

    def merge(self, onto: str, commit: str, message: str) -> str | None:
        """Merge without a worktree; None means the merge conflicts."""
        if self.is_ancestor(commit, onto):
            return onto
        if self.is_ancestor(onto, commit):
            return commit
        done = git(
            self.repo,
            *CLEAN,
            "merge-tree",
            "--write-tree",
            onto,
            commit,
            env=self._env,
            check=False,
        )
        if done.returncode == 1:
            return None
        if done.returncode != 0:
            detail = done.stderr.decode(errors="replace").strip()
            raise GitError(f"git merge-tree failed: {detail}")
        tree = done.stdout.decode().splitlines()[0]
        return self._text(self.repo, "commit-tree", tree, "-p", onto, "-p", commit, "-m", message)

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        done = git(
            self.repo, "merge-base", "--is-ancestor", ancestor, commit, env=self._env, check=False
        )
        if done.returncode > 1:
            raise GitError(f"git merge-base failed: {done.stderr.decode(errors='replace').strip()}")
        return done.returncode == 0

    def changes(self, base: str, commit: str) -> tuple[Change, ...]:
        """Entries `commit` adds, changes, or deletes against `base`, with their raw modes."""
        listing = self._git(
            self.repo, "diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", base, commit
        ).split(b"\0")
        found: list[Change] = []
        for header, path in zip(listing[0::2], listing[1::2], strict=False):
            _, new_mode, _, _, status = header.decode().lstrip(":").split(" ")
            name = path.decode(errors="surrogateescape")
            found.append(Change(name, new_mode, status == "D"))
        return tuple(sorted(found, key=lambda change: change.path))

    def changed_paths(self, base: str, commit: str) -> tuple[str, ...]:
        return tuple(change.path for change in self.changes(base, commit))

    def ref(self, name: str) -> str | None:
        found = self._git(self.repo, "show-ref", "--verify", "--hash", name, check=False)
        return found.decode().strip() or None

    def set_ref(self, name: str, new: str, expected: str | None) -> bool:
        old = expected or ZERO
        done = git(self.repo, *CLEAN, "update-ref", name, new, old, env=self._env, check=False)
        if done.returncode == 0:
            return True
        if self.ref(name) == expected:
            raise GitError(f"git update-ref failed: {done.stderr.decode(errors='replace').strip()}")
        return False

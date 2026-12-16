"""A bare git repository the controller owns, with per-attempt worktrees."""

import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_store.gitio import GitError, git, text

SOURCE_REFS = "refs/relay/source"
KEPT_REFS = "refs/relay/kept"
ZERO = "0" * 40
COMMIT_ID = re.compile(r"[0-9a-f]{4,64}")
CLEAN = ("-c", "core.hooksPath=/dev/null")


class WorkspaceError(Exception):
    pass


class TooLargeError(Exception):
    pass


@dataclass(frozen=True)
class Change:
    path: str
    mode: str
    deleted: bool
    before: str = field(default="", compare=False)
    after: str = field(default="", compare=False)


def _tidy(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", name)[:40]


def _safe(tree: Path, path: str) -> Path:
    parts = Path(path).parts
    if (
        not parts
        or ".." in parts
        or ".git" in {p.lower() for p in parts}
        or Path(path).is_absolute()
    ):
        raise ValueError(f"{path} is not a path a tree may hold")
    return tree.joinpath(*parts)


def _place(tree: Path, mode: str, path: str, content: bytes) -> None:
    target = _safe(tree, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == "120000":
        os.symlink(os.fsdecode(content), target)
        return
    target.write_bytes(content)
    target.chmod(0o755 if mode == "100755" else 0o644)


def commit_environment(when: datetime, identity: CommitIdentity = PLACEHOLDER) -> dict[str, str]:
    """No ambient git configuration, and the identity relay's commits carry."""
    stamp = f"{int(when.astimezone(UTC).timestamp())} +0000"
    return {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "0",
        "GIT_AUTHOR_NAME": identity.name,
        "GIT_AUTHOR_EMAIL": identity.email,
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_NAME": identity.name,
        "GIT_COMMITTER_EMAIL": identity.email,
        "GIT_COMMITTER_DATE": stamp,
    }


class Workspace:
    def __init__(self, root: Path, when: datetime, identity: CommitIdentity = PLACEHOLDER) -> None:
        self.root = root
        self.repo = root / "repo.git"
        self._env = commit_environment(when, identity)
        self.identity = identity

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

    def borrow(self, repository: Path) -> None:
        """Read the objects of the repository at `repository` in place, writing nothing to it."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.repo / "HEAD").exists():
            self._git(self.root, "init", "--quiet", "--bare", str(self.repo))
        found = git(
            repository, "rev-parse", "--path-format=absolute", "--git-path", "objects", check=False
        )
        objects = found.stdout.decode(errors="surrogateescape").strip()
        if found.returncode != 0 or not objects:
            raise WorkspaceError(f"{repository} is not a git repository")
        info = self.repo / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "alternates").write_text(f"{objects}\n", encoding="utf-8")

    def resolve(self, repository: Path, revision: str) -> str:
        """The commit id `revision` names in the repository at `repository`."""
        if revision.startswith("-"):
            raise WorkspaceError(f"{revision} is not a revision")
        found = git(
            repository, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}", check=False
        )
        commit = found.stdout.decode().strip()
        if found.returncode != 0 or not self.has_commit(commit):
            raise WorkspaceError(f"{revision} is not a commit in {repository}")
        return commit

    def merge_base(self, first: str, second: str) -> str | None:
        done = git(self.repo, "merge-base", first, second, env=self._env, check=False)
        if done.returncode == 1:
            return None
        if done.returncode != 0:
            raise GitError(f"git merge-base failed: {done.stderr.decode(errors='replace').strip()}")
        return done.stdout.decode().strip()

    def write_bundle(self, name: str, commit: str, base: str, target: Path) -> None:
        """Write `target` as a bundle of `commit` and the objects it needs beyond `base`."""
        ref = f"{KEPT_REFS}/{name}"
        self._git(self.repo, "update-ref", ref, commit)
        try:
            self._git(self.repo, "bundle", "create", "--quiet", str(target), ref, f"^{base}")
        except GitError as error:
            lines = str(error).splitlines()
            raise WorkspaceError(f"cannot bundle {commit}: {lines[-1]}") from error

    def author(self, commit: str) -> str:
        return self._text(self.repo, "log", "-1", "--format=%an <%ae>", commit)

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
        """The tree of `commit` as plain files in a fresh temporary directory, byte for byte.

        Blobs are copied as stored, with no attribute processing, and no repository is in or
        behind the directory.
        """
        entries = self._entries(commit)
        found = self._blobs({sha for _, kind, sha, _ in entries if kind == "blob"})
        tree = Path(tempfile.mkdtemp(prefix=f"relay-{_tidy(name)}-"))
        try:
            for mode, kind, sha, path in entries:
                if kind == "blob":
                    _place(tree, mode, path, found[sha])
                elif kind == "commit":
                    _safe(tree, path).mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as error:
            shutil.rmtree(tree, ignore_errors=True)
            raise GitError(f"cannot export {commit}: {error}") from error
        except BaseException:
            shutil.rmtree(tree, ignore_errors=True)
            raise
        return tree

    def blob(self, commit: str, path: str, limit: int = 8 << 20) -> bytes | None:
        """The bytes of the regular file `path` at the root of `commit`, or None when it has
        none. A link, a directory or a file over `limit` bytes raises WorkspaceError."""
        listed = self._git(self.repo, "ls-tree", "-z", commit, "--", path).split(b"\0")[0]
        if not listed:
            return None
        mode, kind, sha = listed.partition(b"\t")[0].decode().split(" ")
        if kind != "blob" or mode not in ("100644", "100755"):
            raise WorkspaceError(f"{path} is not a regular file")
        if int(self._text(self.repo, "cat-file", "-s", sha)) > limit:
            raise WorkspaceError(f"{path} is over {limit >> 20} MiB")
        return self._git(self.repo, "cat-file", "blob", sha)

    def has_path(self, commit: str, path: str) -> bool:
        """Whether `commit` has a file, link or directory at `path`."""
        return bool(self._git(self.repo, "ls-tree", "-z", commit, "--", path).strip(b"\0"))

    def tree_id(self, commit: str, path: str) -> str | None:
        """The object id of the directory `path` in `commit`, or None when it has none."""
        listed = self._git(self.repo, "ls-tree", "-d", "-z", commit, "--", path).split(b"\0")[0]
        return listed.partition(b"\t")[0].decode().split(" ")[2] if listed else None

    def paths(self, commit: str) -> tuple[str, ...]:
        """Every file and gitlink path in the tree of `commit`."""
        return tuple(path for _, _, _, path in self._entries(commit))

    def _entries(self, commit: str) -> list[tuple[str, str, str, str]]:
        listing = self._git(self.repo, "ls-tree", "-r", "-z", "--full-tree", commit)
        found = []
        for item in listing.split(b"\0"):
            if item:
                head, _, path = item.partition(b"\t")
                mode, kind, sha = head.decode().split(" ")
                found.append((mode, kind, sha, path.decode(errors="surrogateescape")))
        return found

    def _blobs(self, shas: set[str]) -> dict[str, bytes]:
        if not shas:
            return {}
        done = git(
            self.repo,
            *CLEAN,
            "cat-file",
            "--batch",
            env=self._env,
            stdin="".join(f"{sha}\n" for sha in sorted(shas)).encode(),
        )
        data, at, found = done.stdout, 0, {}
        while at < len(data):
            end = data.index(b"\n", at)
            fields = data[at:end].decode().split(" ")
            if len(fields) != 3:
                raise GitError(f"git cannot read object {fields[0]}")
            size = int(fields[2])
            found[fields[0]] = data[end + 1 : end + 1 + size]
            at = end + 1 + size + 1
        return found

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
            _, new_mode, before, after, status = header.decode().lstrip(":").split(" ")
            name = path.decode(errors="surrogateescape")
            found.append(Change(name, new_mode, status == "D", before, after))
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

    def subject(self, commit: str) -> str:
        return self._text(self.repo, "log", "-1", "--format=%s", commit)

    def _stream(self, args: tuple[str, ...], limit: int, timeout: float) -> bytes:
        """Output of a git command in this repository, refused past `limit` bytes or `timeout`."""
        env = os.environ | {"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"} | self._env
        process = subprocess.Popen(
            ["git", "-C", str(self.repo), *CLEAN, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        assert process.stdout is not None
        late = threading.Event()

        def expire() -> None:
            late.set()
            process.kill()

        timer = threading.Timer(timeout, expire)
        timer.start()
        try:
            data = process.stdout.read(limit + 1)
            if len(data) > limit:
                raise TooLargeError("the diff is larger than the scan can hold")
            status = process.wait()
        finally:
            timer.cancel()
            process.kill()
            process.wait()
            process.stdout.close()
        if late.is_set():
            raise GitError(f"git {args[0]} timed out after {timeout:g} seconds")
        if status != 0:
            raise GitError(f"git {args[0]} failed with status {status}")
        return data

    def patch(self, base: str, commit: str, limit: int) -> str | None:
        """The unified diff from `base` to `commit` as text, or None when it is over `limit` bytes."""
        args = ("diff", "--no-ext-diff", "--no-textconv", "--text", "--no-renames", base, commit)
        try:
            return self._stream(args, limit, 30).decode("utf-8", errors="replace")
        except TooLargeError:
            return None

    def added_lines(
        self,
        base: str,
        commit: str,
        *,
        max_files: int,
        max_bytes: int,
        max_stream: int,
        timeout: float = 60,
    ) -> dict[str, bytes]:
        """For each regular file `commit` adds or changes against `base`, the lines it adds.

        Every file is read as text, whatever git thinks of it. Deletions and entries that are not
        regular files are left out. More than `max_files` files, `max_bytes` of added text, or
        `max_stream` bytes of added and removed text together raises TooLargeError. A type change
        is two patches for one record, a delete and then a create; the create is the one read.
        """
        raw = (
            *("diff-tree", "-r", "-z", "--raw", "-p", "-U0", "--no-renames", "--text"),
            *("--no-ext-diff", "--no-textconv", "--no-abbrev", "--diff-filter=AMT", base, commit),
        )
        data = self._stream(raw, max_stream, timeout)
        entries: list[tuple[str, str, str]] = []
        at = 0
        while data[at : at + 1] == b":":
            header_end = data.index(b"\0", at)
            path_end = data.index(b"\0", header_end + 1)
            fields = data[at:header_end].decode().split(" ")
            path = data[header_end + 1 : path_end].decode(errors="surrogateescape")
            entries.append((fields[1], fields[-1], path))
            at = path_end + 1
        blocks = (b"\n" + data[at:].lstrip(b"\0")).split(b"\ndiff --git ")[1:]
        wanted = sum(2 if status == "T" else 1 for _, status, _ in entries)
        if len(blocks) != wanted:
            raise GitError(f"git gave {len(blocks)} patches for {len(entries)} changed files")
        found: dict[str, bytes] = {}
        total = 0
        position = 0
        for mode, status, path in entries:
            position += 2 if status == "T" else 1
            if mode not in ("100644", "100755"):
                continue
            _, _, hunks = blocks[position - 1].partition(b"\n@@ ")
            lines = hunks.split(b"\n")[1:] if hunks else []
            text = b"".join(line[1:] + b"\n" for line in lines if line[:1] == b"+")
            total += len(text)
            if len(found) >= max_files or total > max_bytes:
                raise TooLargeError(f"more than {max_files} files or {max_bytes} bytes were added")
            found[path] = text
        return found

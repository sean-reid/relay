"""What a running attempt's copy of the tree differs from its base commit by.

The agent writes the copy, so git reads it through a git directory of this module's own: no
configuration names a filter, a hook or a monitor for the copy's files to set off. The index
holds no submodule and gets no repository the agent made, because git runs `git status` inside
one, under the configuration found there.
"""

import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from relay_controller.workspace import CLEAN
from relay_domain.progress import MAX_PATHS, ChangedPath, Diffstat
from relay_store.gitio import GitError, git
from relay_worker.tool_calls import clip, redact

TIME_LIMIT = 2.0
_SETTINGS = (
    "core.bare=false",
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.attributesFile=/dev/null",
    "core.excludesFile=/dev/null",
    "core.autocrlf=false",
    # A staged copy keeps each file's time and size, so an untouched file is not read.
    "core.checkStat=minimal",
    "core.trustctime=false",
    "core.bigFileThreshold=1m",
)
_ENVIRONMENT = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "0",
    "GIT_ATTR_NOSYSTEM": "1",
}


class Diffstats:
    """The diffstat of one attempt, measured against the commit `tree` has checked out. A
    measure that cannot finish within `time_limit` seconds answers None."""

    def __init__(self, tree: Path, time_limit: float = TIME_LIMIT) -> None:
        self._tree = tree
        self._time_limit = time_limit
        self._scratch: Path | None = None
        self._closed = False
        self._base = ""
        self._submodules: tuple[str, ...] = ()

    def _prepare(self, deadline: float) -> Path:
        if self._closed:
            raise GitError("the attempt is over")
        if self._scratch is not None:
            return self._scratch
        # Without this, git would walk up to whatever repository holds the directory.
        if not (self._tree / ".git").exists():
            raise GitError("the tree is not a repository")

        def asked(*args: str) -> str:
            found = git(self._tree, *CLEAN, *args, env=_ENVIRONMENT, timeout=_left(deadline))
            return found.stdout.decode(errors="surrogateescape").strip()

        base = asked("rev-parse", "--verify", "HEAD")
        common = asked("rev-parse", "--path-format=absolute", "--git-common-dir")
        index = asked("rev-parse", "--path-format=absolute", "--git-path", "index")
        scratch = Path(tempfile.mkdtemp(prefix="relay-diffstat-"))
        try:
            (scratch / "refs").mkdir()
            (scratch / "objects" / "info").mkdir(parents=True)
            (scratch / "objects" / "info" / "alternates").write_text(
                f"{common}/objects\n", encoding="utf-8", errors="surrogateescape"
            )
            (scratch / "HEAD").write_text("ref: refs/heads/scratch\n", encoding="utf-8")
            shutil.copy2(index, scratch / "base-index")
            self._submodules = _drop_submodules(self._tree, scratch / "base-index", deadline)
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        self._scratch, self._base = scratch, base
        return scratch

    def measure(
        self, copy: Path, discard: Sequence[str] = (), hidden: Sequence[str] = ()
    ) -> Diffstat | None:
        deadline = time.monotonic() + self._time_limit
        try:
            scratch = self._prepare(deadline)
            shutil.copy2(scratch / "base-index", scratch / "index")
            settings = [part for setting in _SETTINGS for part in ("-c", setting)]
            paths = (
                ".",
                *(f":(exclude,glob){pattern}" for pattern in discard),
                *(f":(exclude,literal){path}" for path in self._submodules),
            )

            def run(*args: str, stdin: bytes | None = None) -> bytes:
                return git(
                    copy,
                    f"--git-dir={scratch}",
                    "--work-tree=.",
                    *settings,
                    *args,
                    env={**_ENVIRONMENT, "GIT_INDEX_FILE": str(scratch / "index")},
                    stdin=stdin,
                    timeout=_left(deadline),
                ).stdout

            others = run("ls-files", "-z", "--others", "--exclude-standard", "--", *paths)
            # A name ending in a slash is a repository of the agent's own.
            new = [path for path in others.split(b"\0") if path and not path.endswith(b"/")]
            if new:
                run(
                    "--literal-pathspecs",
                    "add",
                    "--intent-to-add",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    stdin=b"\0".join(new),
                )
            listed = run(
                "diff",
                "--numstat",
                "-z",
                "-M",
                "--no-ext-diff",
                "--no-textconv",
                "--ignore-submodules=all",
                self._base,
                "--",
                *paths,
            )
            return _stat(listed, hidden)
        except (GitError, OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def close(self) -> None:
        self._closed = True
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None


def _drop_submodules(tree: Path, index: Path, deadline: float) -> tuple[str, ...]:
    """Take the submodules out of `index` and name them. `tree` is the host's own checkout."""
    env = {**_ENVIRONMENT, "GIT_INDEX_FILE": str(index)}
    listed = git(tree, *CLEAN, "ls-files", "-s", "-z", env=env, timeout=_left(deadline)).stdout
    found = tuple(
        entry.split(b"\t", 1)[1].decode(errors="surrogateescape")
        for entry in listed.split(b"\0")
        if entry.startswith(b"160000 ")
    )
    if found:
        remove = ("update-index", "--force-remove", "--", *found)
        git(tree, *CLEAN, *remove, env=env, timeout=_left(deadline))
    return found


def _left(deadline: float) -> float:
    return max(0.001, deadline - time.monotonic())


def _count(field: bytes) -> int | None:
    return None if field == b"-" else int(field)


def _stat(listed: bytes, hidden: Sequence[str]) -> Diffstat:
    """`git diff --numstat -z`: a rename leaves its path empty and names both after it."""
    parts = iter(listed.split(b"\0"))
    found: list[tuple[int | None, int | None, bytes]] = []
    for part in parts:
        if not part:
            continue
        added, removed, path = part.split(b"\t", 2)
        if not path:
            next(parts)
            path = next(parts)
        found.append((_count(added), _count(removed), path))
    most = sorted(found, key=lambda each: (-((each[0] or 0) + (each[1] or 0)), each[2]))
    return Diffstat(
        files=len(found),
        added=sum(added or 0 for added, _, _ in found),
        removed=sum(removed or 0 for _, removed, _ in found),
        paths=tuple(
            ChangedPath(
                path=clip(redact(path.decode(errors="replace"), hidden), keep_end=True),
                added=added,
                removed=removed,
            )
            for added, removed, path in most[:MAX_PATHS]
        ),
    )

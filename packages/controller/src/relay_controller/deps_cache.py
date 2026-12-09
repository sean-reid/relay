"""The directory of finished installs, keyed by what went into them.

    entries/<key>/         one finished install: `tree/` and `manifest.json`
    tmp/<key>.<id>/        a build in progress; never counted, removed when its builder is gone
    locks/<key>.build      held exclusively while a key is built
    locks/<key>.use        held shared while an entry is mounted; pruning needs it exclusively
    trash/                 entries on their way out

An entry appears with one rename of a directory that was complete, so a crash leaves nothing
that counts. It is never writable by a sandbox: it is mounted read-only and its files carry no
write bit. Before each use the tree is compared with the manifest by path, kind, size, mode and
modification time; the content of every file is hashed the first time a Cache object uses it.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from relay_controller.deps_types import DependencyOutageError

FORMAT = 1
MANIFEST = "manifest.json"
TREE = "tree"
BUILD_WAIT_SECONDS = 3600.0
POLL_SECONDS = 0.25


def _remove(path: Path) -> None:
    def writable(function: Any, name: str, error: Any) -> None:
        with contextlib.suppress(OSError):
            os.chmod(os.path.dirname(name), 0o700)
            os.chmod(name, 0o700)
            function(name)

    shutil.rmtree(path, onerror=writable)


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def describe(tree: Path, *, hashes: bool = True) -> dict[str, Any]:
    """Every directory, file and link under `tree`: kind, size, mode, mtime, and for a file its
    sha256 when `hashes` is set."""
    found: dict[str, Any] = {}
    for base, directories, names in os.walk(tree):
        for name in (*directories, *names):
            path = Path(base, name)
            info = path.lstat()
            relative = path.relative_to(tree).as_posix()
            if stat.S_ISLNK(info.st_mode):
                found[relative] = ["l", os.readlink(path)]
            elif stat.S_ISDIR(info.st_mode):
                found[relative] = ["d"]
            elif stat.S_ISREG(info.st_mode):
                mode = info.st_mode & 0o111
                entry: list[Any] = ["f", info.st_size, mode, info.st_mtime_ns]
                found[relative] = entry + ([_hash(path)] if hashes else [])
            else:
                found[relative] = ["x"]
    return found


def protect(tree: Path) -> None:
    """Remove every write bit from `tree`, directories last."""
    for base, directories, names in os.walk(tree, topdown=False):
        for name in names:
            path = Path(base, name)
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)
        for name in directories:
            path = Path(base, name)
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)
    tree.chmod(tree.stat().st_mode & ~0o222)


class Cache:
    def __init__(self, root: Path, max_bytes: int = 4 << 30) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self._hashed: set[str] = set()
        for name in ("entries", "tmp", "locks", "trash"):
            (root / name).mkdir(parents=True, exist_ok=True)

    def entry(self, key: str) -> Path:
        return self.root / "entries" / key

    def _lock(self, name: str) -> Path:
        return self.root / "locks" / name

    @contextlib.contextmanager
    def _held(self, name: str, mode: int, *, wait: float = 0.0) -> Iterator[bool]:
        descriptor = os.open(self._lock(name), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait
        got = False
        try:
            while True:
                try:
                    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    got = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(POLL_SECONDS)
            yield got
        finally:
            os.close(descriptor)

    @contextlib.contextmanager
    def using(self, key: str) -> Iterator[dict[str, Any] | None]:
        """The manifest of the entry for `key` while it is held in use, or None when there is no
        entry or it is damaged; a damaged one has been taken out of the way."""
        with self._held(f"{key}.use", fcntl.LOCK_SH, wait=BUILD_WAIT_SECONDS) as got:
            if not got:
                raise DependencyOutageError(f"the entry {key[:12]} is being removed")
            found = self.read(key)
            if found is not None:
                with contextlib.suppress(OSError):
                    os.utime(self._lock(f"{key}.use"))
            yield found

    def read(self, key: str) -> dict[str, Any] | None:
        path = self.entry(key)
        try:
            manifest = json.loads((path / MANIFEST).read_text("utf-8"))
        except (OSError, ValueError):
            if path.exists():
                self.discard(key)
            return None
        if manifest.get("format") != FORMAT or manifest.get("key") != key:
            self.discard(key)
            return None
        if not self._intact(key, path, manifest):
            self.discard(key)
            return None
        return manifest  # type: ignore[no-any-return]

    def _intact(self, key: str, path: Path, manifest: dict[str, Any]) -> bool:
        if manifest.get("empty"):
            return True
        deep = key not in self._hashed
        try:
            now = describe(path / TREE, hashes=deep)
        except OSError:
            return False
        before = manifest["files"]
        if set(now) != set(before):
            return False
        for name, item in now.items():
            was = before[name]
            if item[:4] != was[:4] or (deep and item[4:] != was[4:]):
                return False
        self._hashed.add(key)
        return True

    def acquire(
        self, stack: contextlib.ExitStack, key: str, build: Callable[[Path], dict[str, Any]]
    ) -> dict[str, Any]:
        """The manifest of the entry for `key`, built first when there is none. The entry stays
        in use until `stack` closes."""
        for _ in range(3):
            manifest = stack.enter_context(self.using(key))
            if manifest is not None:
                return manifest
            with self.building(key) as work:
                if self.read(key) is None:
                    self.commit(key, work, build(work))
        raise DependencyOutageError(f"the entry {key[:12]} would not stay in the cache")

    def discard(self, key: str) -> None:
        """Move the entry for `key` out of the way at once and delete it."""
        target = self.root / "trash" / f"{key}.{uuid.uuid4().hex[:8]}"
        try:
            os.rename(self.entry(key), target)
        except FileNotFoundError:
            return
        _remove(target)
        self._hashed.discard(key)

    @contextlib.contextmanager
    def building(self, key: str) -> Iterator[Path]:
        """A new directory for building `key`, with the build lock held; an earlier builder's
        leftovers for this key are gone."""
        with self._held(f"{key}.build", fcntl.LOCK_EX, wait=BUILD_WAIT_SECONDS) as got:
            if not got:
                raise DependencyOutageError(f"another build of {key[:12]} did not finish in time")
            for old in (self.root / "tmp").glob(f"{key}.*"):
                _remove(old)
            work = self.root / "tmp" / f"{key}.{uuid.uuid4().hex[:8]}"
            work.mkdir()
            try:
                yield work
            finally:
                if work.exists():
                    _remove(work)

    def commit(self, key: str, work: Path, manifest: dict[str, Any]) -> None:
        """Make `work`, a finished build, the entry for `key` with one rename."""
        body = {"format": FORMAT, "key": key, **manifest}
        (work / MANIFEST).write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
        if (work / TREE).exists():
            protect(work / TREE)
        self.discard(key)
        os.rename(work, self.entry(key))

    def prune(self, keep: frozenset[str] = frozenset()) -> int:
        """Remove the entries used longest ago, never one in use or in `keep`, until the rest
        fit `max_bytes`. Builds whose builder is gone are removed too. Returns entries removed."""
        for old in (self.root / "tmp").iterdir():
            key = old.name.split(".")[0]
            with self._held(f"{key}.build", fcntl.LOCK_EX) as free:
                if free:
                    _remove(old)
        for old in (self.root / "trash").iterdir():
            _remove(old)
        sizes: list[tuple[float, str, int]] = []
        for path in (self.root / "entries").iterdir():
            try:
                size = int(json.loads((path / MANIFEST).read_text("utf-8")).get("bytes", 0))
            except (OSError, ValueError):
                size = 0
            used = self._lock(f"{path.name}.use")
            stamp = used.stat().st_mtime if used.exists() else path.stat().st_mtime
            sizes.append((stamp, path.name, size))
        total = sum(size for _, _, size in sizes)
        removed = 0
        for _, key, size in sorted(sizes):
            if total <= self.max_bytes:
                break
            if key in keep:
                continue
            with self._held(f"{key}.use", fcntl.LOCK_EX) as free:
                if free:
                    self.discard(key)
                    total -= size
                    removed += 1
        return removed

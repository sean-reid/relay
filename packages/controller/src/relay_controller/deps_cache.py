"""The directory of finished installs, keyed by what went into them.

    entries/<key>.<id>/    one finished install: `tree/` and `manifest.json`; the id is new for
                           each build, so a path that was deleted is never used again (Docker
                           Desktop refuses to mount one that was)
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
        with contextlib.suppress(OSError):
            os.chmod(name, 0o700)
        with contextlib.suppress(OSError):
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
        found = sorted((self.root / "entries").glob(f"{key}.*"))
        return found[-1] if found else self.root / "entries" / f"{key}.0"

    def _lock(self, name: str) -> Path:
        return self.root / "locks" / name

    def _same(self, descriptor: int, name: str) -> bool:
        """Whether the lock file `name` is still the file `descriptor` has open: a prune unlinks
        the files of an entry it removes, and a lock taken on the old file excludes nobody."""
        try:
            return os.fstat(descriptor).st_ino == os.stat(self._lock(name)).st_ino
        except FileNotFoundError:
            return False

    @contextlib.contextmanager
    def _held(
        self, name: str, mode: int, *, wait: float = 0.0, create: bool = True
    ) -> Iterator[bool]:
        """Hold the flock `mode` on the lock file `name` for the block, and say whether it was
        got within `wait` seconds. With `create` false a lock file that does not exist is held by
        nobody, and the answer is yes without making one."""
        deadline = time.monotonic() + wait
        descriptor: int | None = None
        got = False
        while True:
            try:
                flags = os.O_RDWR | (os.O_CREAT if create else 0)
                descriptor = os.open(self._lock(name), flags, 0o600)
            except FileNotFoundError:
                got = True
                break
            locked = False
            while True:
                try:
                    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(POLL_SECONDS)
            if not locked:
                break
            if self._same(descriptor, name):
                got = True
                break
            os.close(descriptor)
            descriptor = None
        try:
            yield got
        finally:
            if descriptor is not None:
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
        """The manifest of the entry for `key` when it is whole, else None. An entry that is
        damaged, in any way a manifest or the files can be, is moved out of the way and not
        deleted: another run may have it mounted."""
        path = self.entry(key)
        try:
            text = (path / MANIFEST).read_text("utf-8")
        except (OSError, ValueError):
            if path.exists():
                self.discard(key)
            return None
        try:
            manifest = json.loads(text)
        except (ValueError, RecursionError):
            manifest = None
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != FORMAT
            or manifest.get("key") != key
            or not self._intact(key, path, manifest)
        ):
            self.discard(key)
            return None
        return manifest

    def _intact(self, key: str, path: Path, manifest: dict[str, Any]) -> bool:
        try:
            return self._compare(key, path, manifest)
        except (KeyError, TypeError, IndexError, AttributeError, ValueError, OSError):
            return False

    def _compare(self, key: str, path: Path, manifest: dict[str, Any]) -> bool:
        if manifest.get("empty"):
            return True
        deep = key not in self._hashed
        now = describe(path / TREE, hashes=deep)
        before = manifest["files"]
        if not isinstance(before, dict) or set(now) != set(before):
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
        """Move the entry for `key` out of the way at once. It is deleted only by a prune that
        holds the key's use lock exclusively, since a run that has it mounted holds it shared."""
        for path in sorted((self.root / "entries").glob(f"{key}.*")):
            target = self.root / "trash" / f"{key}.{uuid.uuid4().hex[:8]}"
            with contextlib.suppress(FileNotFoundError):
                os.rename(path, target)
        self._hashed.discard(key)

    def timeouts(self, key: str) -> tuple[int, str]:
        """How many times in a row the build of `key` timed out, and what the last said."""
        try:
            found = json.loads(self._lock(f"{key}.timeouts").read_text("utf-8"))
            return int(found.get("count", 0)), str(found.get("last", ""))
        except (OSError, ValueError, AttributeError, TypeError):
            return 0, ""

    def timed_out(self, key: str, what: str) -> int:
        """Count one more timeout of the build of `key` in a row, kept beside the locks, and say
        how many there are."""
        path = self._lock(f"{key}.timeouts")
        count = self.timeouts(key)[0]
        count += 1
        scratch = path.with_suffix(f".{uuid.uuid4().hex[:6]}")
        scratch.write_text(json.dumps({"count": count, "last": what[:300]}), encoding="utf-8")
        os.replace(scratch, path)
        return count

    def succeeded(self, key: str) -> None:
        """Forget the timeouts of `key`: a build or a use went through."""
        self._lock(f"{key}.timeouts").unlink(missing_ok=True)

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
        os.rename(work, self.root / "entries" / f"{key}.{time.time_ns():x}")

    def prune(self, keep: frozenset[str] = frozenset()) -> int:
        """Remove the entries used longest ago, never one in use or in `keep`, until the rest
        fit `max_bytes`. Builds whose builder is gone are removed too. Returns entries removed."""
        for old in (self.root / "tmp").iterdir():
            key = old.name.split(".")[0]
            with self._held(f"{key}.build", fcntl.LOCK_EX, create=False) as free:
                if free:
                    _remove(old)
        for old in (self.root / "trash").iterdir():
            with self._held(f"{old.name.split('.')[0]}.use", fcntl.LOCK_EX, create=False) as free:
                if free:
                    _remove(old)
        sizes: list[tuple[float, str, int]] = []
        for path in (self.root / "entries").iterdir():
            try:
                size = int(json.loads((path / MANIFEST).read_text("utf-8")).get("bytes", 0))
            except (OSError, ValueError, AttributeError, TypeError, RecursionError):
                size = 0
            key = path.name.split(".")[0]
            used = self._lock(f"{key}.use")
            try:
                stamp = used.stat().st_mtime if used.exists() else path.stat().st_mtime
            except OSError:
                continue
            sizes.append((stamp, key, size))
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
                    for old in (self.root / "trash").glob(f"{key}.*"):
                        _remove(old)
                    self._forget(key)
                    total -= size
                    removed += 1
        return removed

    def _forget(self, key: str) -> None:
        """Remove the lock files of a key whose entry is gone. The caller holds its use lock, and
        the build and timeout files go only when no build of the key is running."""
        with self._held(f"{key}.build", fcntl.LOCK_EX, create=False) as idle:
            if idle:
                for name in ("timeouts", "build"):
                    self._lock(f"{key}.{name}").unlink(missing_ok=True)
        self._lock(f"{key}.use").unlink(missing_ok=True)

"""Watching what a running container writes to the host, and ending it when it writes too much."""

import contextlib
import errno
import logging
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.sandbox_tree import Limits, open_up

LOG = logging.getLogger("relay.scratch")

MAX_INSTALLED_BYTES = 3 << 29
MAX_FILES = 150_000
DISK_RESERVE = 2 << 30
INTERVAL_SECONDS = 0.5
# A walk is followed by at least this many times its own length, so a large tree costs a bounded
# share of one core.
WALK_SHARE = 4
# Time for a stopped container's scratch to be removed before the full disk stops another.
GRACE_SECONDS = 10.0
UNMEASURED = "it left a directory that cannot be read, so its size cannot be measured"
UNREADABLE = frozenset({errno.EACCES, errno.EPERM, errno.ENAMETOOLONG})


def allowance(limits: Limits) -> Limits:
    """What a container may add to one writable mount while it runs: twice what may be taken back
    from it, for the temporary and discarded files that are never taken back, and never less than
    an install may be, since a setup installs into the tree."""
    return Limits(
        max(2 * limits.max_bytes, MAX_INSTALLED_BYTES),
        max(2 * limits.max_entries, MAX_FILES),
    )


@dataclass(frozen=True)
class Measured:
    size: int
    entries: int
    unread: frozenset[str]


def _identity(directory: str) -> str:
    """What names a directory the host cannot open, through a rename where its stat is allowed."""
    try:
        info = os.lstat(directory)
    except OSError:
        return directory
    return f"{info.st_dev}:{info.st_ino}"


def measure(root: Path, max_bytes: int = sys.maxsize, max_entries: int = sys.maxsize) -> Measured:
    """The bytes (the larger of apparent and allocated size) of the regular files under `root`,
    each file once however many names it has, and the entries there, counted only until either
    limit is passed. No link is followed. `unread` names the directories the host was not
    allowed to look into."""
    size, count = 0, 0
    unread: set[str] = set()
    linked: set[tuple[int, int]] = set()
    pending = [os.fspath(root)]
    while pending and size <= max_bytes and count <= max_entries:
        directory = pending.pop()
        try:
            opened = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            if error.errno in UNREADABLE:
                unread.add(_identity(directory))
            continue
        try:
            with os.scandir(opened) as entries:
                for entry in entries:
                    count += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        if error.errno in UNREADABLE:
                            unread.add(_identity(directory))
                        continue
                    if stat.S_ISREG(info.st_mode):
                        if info.st_nlink > 1:
                            if (info.st_dev, info.st_ino) in linked:
                                continue
                            linked.add((info.st_dev, info.st_ino))
                        size += max(info.st_size, info.st_blocks * 512)
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(os.path.join(directory, entry.name))
                    if size > max_bytes or count > max_entries:
                        break
        except OSError:
            continue
        finally:
            os.close(opened)
    return Measured(size, count, frozenset(unread))


@dataclass(frozen=True)
class Watched:
    """How a step's own containers are watched where the default does not fit: `caps` is all a
    mount may hold, by its source, in place of what it may add to what it started with."""

    caps: Mapping[Path, Limits]
    reserve: int = DISK_RESERVE
    interval: float = INTERVAL_SECONDS


@dataclass
class _Mounted:
    source: Path
    target: str
    limit: Limits
    start: Measured


class ScratchWatch:
    """The writable mounts of one container. `overfilled` says why the container is over its own
    limit, `crowded` that the disk ran short while it had grown the most; both start empty."""

    def __init__(
        self,
        mounts: Sequence[tuple[Path, str]],
        limits: Limits,
        watched: Watched | None = None,
    ) -> None:
        watched = watched or Watched({})
        self.interval = watched.interval
        self.overfilled = ""
        self.crowded = ""
        self.grown = 0
        self._reserve = watched.reserve
        self._mounts = [
            _Mounted(source, target, cap, Measured(0, 0, frozenset()))
            if (cap := watched.caps.get(source)) is not None
            else _Mounted(source, target, allowance(limits), measure(source))
            for source, target in mounts
        ]
        self._unread: frozenset[str] = frozenset()
        self._due = 0.0
        self._free = self._room()
        self._headroom = min(each.limit.max_bytes for each in self._mounts)

    def _room(self) -> int:
        found = [sys.maxsize]
        for each in self._mounts:
            with contextlib.suppress(OSError):
                found.append(shutil.disk_usage(each.source).free)
        return min(found)

    def _walk(self) -> tuple[str, frozenset[str]]:
        """Measure every mount: why one is over its limit, or nothing, and what was unread."""
        grown, headroom, why = 0, sys.maxsize, ""
        unread: set[str] = set()
        for each in self._mounts:
            most = each.start.size + each.limit.max_bytes
            found = measure(each.source, most, each.start.entries + each.limit.max_entries)
            added = found.size - each.start.size
            entries = found.entries - each.start.entries
            grown += max(added, 0)
            headroom = min(headroom, each.limit.max_bytes - added)
            unread |= found.unread - each.start.unread
            if added > each.limit.max_bytes:
                why = why or (
                    f"it wrote over {each.limit.max_bytes >> 20} MiB to {each.target} "
                    f"({-(-added >> 20)} MiB reached)"
                )
            elif entries > each.limit.max_entries:
                why = why or (
                    f"it wrote over {each.limit.max_entries} files and directories to "
                    f"{each.target} ({entries} reached)"
                )
        self.grown, self._headroom = grown, headroom
        return why, frozenset(unread)

    def check(self) -> bool:
        """Whether the container is to be stopped now."""
        if self.overfilled or self.crowded:
            return True
        now = time.monotonic()
        free = self._room()
        # A drop in free space larger than the room left does not wait for the next walk.
        if now >= self._due or self._free - free > self._headroom:
            why, unread = self._walk()
            took = time.monotonic() - now
            self._due, self._free = now + WALK_SHARE * took, free
            if not why and unread & self._unread:
                why = UNMEASURED
            self._unread = unread
            if why:
                self.overfilled = why
                return True
        if free < self._reserve and _first_to_go(self):
            self.crowded = f"the disk had under {self._reserve >> 20} MiB free"
            return True
        return False

    def finish(self) -> None:
        """Measure once more after the container ended, so that one that wrote past its limit
        between two polls ends the same way as one caught while it ran."""
        if self.overfilled or self.crowded:
            return
        why, unread = self._walk()
        if not why and unread:
            # Nothing runs in the folders now, so their owner may open them and look.
            for each in self._mounts:
                with contextlib.suppress(OSError):
                    open_up(each.source)
            why, unread = self._walk()
            if not why and unread:
                why = UNMEASURED
        self.overfilled = why


_lock = threading.Lock()
_running: set[ScratchWatch] = set()
_spared_until = 0.0


def _first_to_go(watch: ScratchWatch) -> bool:
    """Whether no running container of this process has grown more, and none was just stopped."""
    global _spared_until
    with _lock:
        now = time.monotonic()
        if now < _spared_until or any(other.grown > watch.grown for other in _running):
            return False
        _spared_until = now + GRACE_SECONDS
        return True


@contextlib.contextmanager
def watching(watch: ScratchWatch | None, kill: Callable[[], object]) -> Iterator[None]:
    """Poll `watch` on a thread of its own while the body runs, calling `kill` once it says so
    and until the body ends. The thread ends with the body however that ends."""
    if watch is None:
        yield
        return
    done = threading.Event()

    def poll() -> None:
        while not done.wait(watch.interval):
            try:
                if watch.check():
                    kill()
            except Exception:
                LOG.warning("a container's scratch space was not checked", exc_info=True)

    thread = threading.Thread(target=poll, name="relay-scratch-watch", daemon=True)
    with _lock:
        _running.add(watch)
    try:
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()
    finally:
        with _lock:
            _running.discard(watch)
    watch.finish()

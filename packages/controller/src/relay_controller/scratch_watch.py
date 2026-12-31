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
from dataclasses import dataclass, field
from pathlib import Path

from relay_controller import sandbox_usage
from relay_controller.sandbox_tree import Limits, open_up

LOG = logging.getLogger("relay.scratch")

MAX_INSTALLED_BYTES = 3 << 29
MAX_FILES = 150_000
DISK_RESERVE = 2 << 30
INTERVAL_SECONDS = 0.5
# The share of the reserve a container has to have written to be blamed for a disk under it.
FLOOR_SHARE = 4
# A walk is followed by at least this many times its own length, so a large tree costs a bounded
# share of one core.
WALK_SHARE = 4
# Time for a stopped container's scratch to be removed before the full disk stops another.
GRACE_SECONDS = 10.0
# A test may close a directory to itself for a moment; one closed this long hides what it holds.
UNREAD_SECONDS = 30.0
PROC = Path("/proc")
# A container whose cgroup is not there this long after it started is in a layout relay misses.
CGROUP_SECONDS = 10.0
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
    """The bytes the regular files under `root` take on the disk and the entries there, counted
    only until either limit is passed. A file or directory is counted once, however many names it
    has or takes on while the walk goes on. No link is followed. `unread` names the directories
    the host was not allowed to look into."""
    size, count = 0, 0
    unread: set[str] = set()
    seen: set[tuple[int, int]] = set()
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
            here = os.fstat(opened)
            if (here.st_dev, here.st_ino) in seen:
                continue
            seen.add((here.st_dev, here.st_ino))
            with os.scandir(opened) as entries:
                for entry in entries:
                    count += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        if error.errno in UNREADABLE:
                            unread.add(_identity(directory))
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(os.path.join(directory, entry.name))
                    elif stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                        seen.add((info.st_dev, info.st_ino))
                        size += info.st_blocks * 512
                    if size > max_bytes or count > max_entries:
                        break
        except OSError:
            continue
        finally:
            os.close(opened)
    return Measured(size, count, frozenset(unread))


def unlinked(cgroup: Path, targets: Sequence[str], most: int) -> dict[str, int]:
    """The bytes on disk of the deleted files a container's processes still hold open, by the
    mount at `targets` they were in. No walk sees them. At most `most` descriptors are read.
    A process that is not dumpable, and a file that is only mapped, are not seen."""
    found: dict[str, int] = dict.fromkeys(targets, 0)
    try:
        processes = (cgroup / "cgroup.procs").read_text().split()
    except OSError:
        return found
    seen: set[tuple[int, int]] = set()
    for process in processes:
        with contextlib.suppress(OSError), _descriptors(process) as descriptors:
            for descriptor in descriptors:
                most -= 1
                if most < 0:
                    return found
                with contextlib.suppress(OSError):
                    info = os.stat(descriptor.path)
                    if info.st_nlink or not stat.S_ISREG(info.st_mode):
                        continue
                    name = os.readlink(descriptor.path)
                    target = next((t for t in targets if name.startswith(f"{t}/")), None)
                    if target is not None and (info.st_dev, info.st_ino) not in seen:
                        seen.add((info.st_dev, info.st_ino))
                        found[target] += info.st_blocks * 512
    return found


_warned = False


def _unseen(why: str) -> None:
    """Say once that deleted files held open cannot be counted on this machine."""
    global _warned
    if not _warned:
        _warned = True
        print(
            f"relay: deleted files a container holds open are not counted: {why}", file=sys.stderr
        )


@contextlib.contextmanager
def _descriptors(process: str) -> Iterator[Iterator[os.DirEntry[str]]]:
    try:
        opened = os.scandir(PROC / process / "fd")
    except PermissionError:
        _unseen("its processes' descriptors cannot be read")
        raise
    with opened as found:
        yield found


def _cgroup_v2() -> bool:
    return (sandbox_usage.CGROUP_ROOT / "cgroup.controllers").exists()


class DiskShortError(OSError):
    """The disk ran short under a running container. `unattributed` says that what the running
    containers were seen to write does not explain it, so no task may be counted for it."""

    def __init__(self, message: str, unattributed: bool = False) -> None:
        super().__init__(errno.ENOSPC, message)
        self.unattributed = unattributed


@dataclass(frozen=True)
class Watched:
    """How a step's own containers are watched where the default does not fit: `caps` is all a
    mount may hold, by its source, in place of what it may add to what it started with."""

    caps: Mapping[Path, Limits]
    reserve: int = field(default_factory=lambda: DISK_RESERVE)
    interval: float = field(default_factory=lambda: INTERVAL_SECONDS)


@dataclass
class _Mounted:
    source: Path
    target: str
    limit: Limits
    start: Measured
    # Bytes there before the container ran that `start` leaves to the limit.
    already: int = 0


def _volume(path: Path) -> int:
    try:
        return path.stat().st_dev
    except OSError:
        return 0


class ScratchWatch:
    """The writable mounts of one container. `overfilled` says why the container is over its own
    limit, `crowded` that the disk ran short and it is to stop for that; both start empty, and
    `unattributed` goes with `crowded` when nothing the containers wrote explains it."""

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
        self.unattributed = False
        self.grown = 0
        self._reserve = watched.reserve
        self._mounts = [
            _Mounted(source, target, cap, Measured(0, 0, frozenset()), measure(source).size)
            if (cap := watched.caps.get(source)) is not None
            else _Mounted(source, target, allowance(limits), measure(source))
            for source, target in mounts
        ]
        self._cgroups: Sequence[Path] = ()
        self._found = False
        self._unread: dict[str, float] = {}
        self._due = 0.0
        self.started = time.monotonic()
        self.walked_at = 0.0
        self.volume = _volume(self._mounts[0].source)
        self.free_at_start = self._free = self._room()
        self._headroom = min(each.limit.max_bytes for each in self._mounts)

    def follow(self, cgroups: Sequence[Path]) -> None:
        """Where the container's cgroup may be, for the files its processes hold open."""
        self._cgroups = cgroups

    def _hidden(self, running: bool) -> dict[str, int]:
        targets = [each.target for each in self._mounts]
        most = max(each.limit.max_entries for each in self._mounts)
        for cgroup in self._cgroups:
            if cgroup.is_dir():
                self._found = True
                return unlinked(cgroup, targets, most)
        late = time.monotonic() - self.started > CGROUP_SECONDS
        if running and late and not self._found and _cgroup_v2():
            _unseen("no cgroup was found for a running container")
        return {}

    def _room(self) -> int:
        found = [sys.maxsize]
        for each in self._mounts:
            with contextlib.suppress(OSError):
                found.append(shutil.disk_usage(each.source).free)
        return min(found)

    def _walk(self, running: bool = True) -> tuple[str, frozenset[str]]:
        """Measure every mount: why one is over its limit, or nothing, and what was unread."""
        grown, headroom, why = 0, sys.maxsize, ""
        unread: set[str] = set()
        hidden = self._hidden(running)
        for each in self._mounts:
            most = each.start.size + each.limit.max_bytes
            found = measure(each.source, most, each.start.entries + each.limit.max_entries)
            added = found.size - each.start.size + hidden.get(each.target, 0)
            entries = found.entries - each.start.entries
            grown += max(added - each.already, 0)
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
        short = free < self._reserve
        # A drop in free space larger than the room left does not wait for the next walk.
        if short or now >= self._due or self._free - free > self._headroom:
            why, unread = self._walk()
            if why:
                # A tree that changes under a walk can mislead one, so a second has to agree.
                why, unread = self._walk()
            self.walked_at = now
            done = time.monotonic()
            self._due, self._free = done + WALK_SHARE * (done - now), free
            self._unread = {name: self._unread.get(name, done) for name in unread}
            if not why and any(done - since >= UNREAD_SECONDS for since in self._unread.values()):
                why = UNMEASURED
            if why:
                self.overfilled = why
                return True
        if not short:
            _room_again(self)
        elif (verdict := _short(self, free, now)) is not None:
            self.unattributed = verdict
            self.crowded = f"the disk had under {self._reserve >> 20} MiB free"
            return True
        return False

    def finish(self) -> None:
        """Measure once more after the container ended, so that one that wrote past its limit
        between two polls ends the same way as one caught while it ran."""
        if self.overfilled or self.crowded:
            return
        why, unread = self._walk(running=False)
        if not why and unread:
            # Nothing runs in the folders now, so their owner may open them and look.
            for each in self._mounts:
                with contextlib.suppress(OSError):
                    open_up(each.source)
            why, unread = self._walk(running=False)
            if not why and unread:
                why = UNMEASURED
        self.overfilled = why


_lock = threading.Lock()
_running: set[ScratchWatch] = set()
_short_since: dict[int, float] = {}
_spared_until = 0.0


def _room_again(watch: ScratchWatch) -> None:
    with _lock:
        _short_since.pop(watch.volume, None)


def _short(watch: ScratchWatch, free: int, now: float) -> bool | None:
    """What a disk under its reserve means for `watch`, which walked at `now`: None to run on,
    False to stop as the container on its volume that grew the most, True to stop because what
    the containers there were seen to write does not account for the space that went."""
    global _spared_until
    with _lock:
        since = _short_since.setdefault(watch.volume, now)
        running = {each for each in _running | {watch} if each.volume == watch.volume}
        # A figure from before the shortage may miss the very writes that caused it.
        if now < _spared_until or any(
            each.started < since and each.walked_at < since for each in running
        ):
            return None
        explained = sum(each.grown for each in running)
        # Measured from when the biggest writer started, so what caches and finished work took
        # before then does not excuse it.
        biggest = max(running, key=lambda each: (each.grown, each.started))
        start = biggest.free_at_start
        small = biggest.grown < watch._reserve // FLOOR_SHARE
        if small or start < watch._reserve or not 0 < start - free <= 2 * explained:
            return True
        if watch.grown < biggest.grown:
            return None
        _spared_until = now + GRACE_SECONDS
        return False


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

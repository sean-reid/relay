"""What a sandbox container used: its cgroup's peak memory and CPU time, read from the host.

The kernel removes a container's cgroup when its process ends, so the files are read while the
container runs and the last reading is kept. CPU seconds are therefore a lower bound: the CPU
used after the last reading is lost. memory.peak counts page cache and tmpfs as well as
anonymous memory. A machine without cgroup v2 under /sys/fs/cgroup
(Docker Desktop, cgroup v1) gives no reading, and nothing is recorded."""

import contextlib
import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from relay_controller.sandbox_cpu import CGROUP_PARENT

CGROUP_ROOT = Path("/sys/fs/cgroup")
SYSTEMD_DEFAULT_PARENT = "system.slice"
FIRST_SAMPLE_SECONDS = 0.1
LAST_SAMPLE_SECONDS = 0.5
_MICROSECONDS = 1_000_000


@dataclass(frozen=True)
class Usage:
    """The most memory a container held, in bytes, and the CPU seconds it had used."""

    peak_memory_bytes: int
    cpu_seconds: float

    def raised_to(self, later: "Usage") -> "Usage":
        """The same container read again: both figures only grow, so the larger of each."""
        return Usage(
            max(self.peak_memory_bytes, later.peak_memory_bytes),
            max(self.cpu_seconds, later.cpu_seconds),
        )

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            max(self.peak_memory_bytes, other.peak_memory_bytes),
            round(self.cpu_seconds + other.cpu_seconds, 6),
        )


def slice_path(parent: str) -> str:
    """The cgroup path of a systemd slice name: `a-b-c.slice` is `a.slice/a-b.slice/a-b-c.slice`,
    and `-.slice` is the root. Anything else, or a name with an empty segment, is returned as
    given."""
    if not parent.endswith(".slice"):
        return parent
    stem = parent.removesuffix(".slice")
    if stem == "-":
        return ""
    names = stem.split("-")
    if "" in names:
        return parent
    return "/".join(f"{'-'.join(names[:depth])}.slice" for depth in range(1, len(names) + 1))


def candidates(container_id: str, root: Path = CGROUP_ROOT) -> list[Path]:
    """Where the container's cgroup directory is: under the worker's cgroup parent, or Docker's
    default one, as the systemd driver names it and then as the cgroupfs driver does."""
    parent = os.environ.get(CGROUP_PARENT, "").strip().strip("/")
    parents = [parent] if parent else [SYSTEMD_DEFAULT_PARENT, "docker"]
    nested = [slice_path(parent) for parent in parents]
    found = [root / path / f"docker-{container_id}.scope" for path in nested]
    return [*found, *(root / parent / container_id for parent in parents)]


def read(directory: Path) -> Usage | None:
    """The usage the cgroup directory holds, or None when it lacks either file or they are not
    what cgroup v2 writes."""
    try:
        peak = int((directory / "memory.peak").read_text().strip())
        stat = (directory / "cpu.stat").read_text().splitlines()
        used = next(int(line.split()[1]) for line in stat if line.startswith("usage_usec "))
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    if peak < 0 or used < 0:
        return None
    return Usage(peak, used / _MICROSECONDS)


class Sampler:
    """Reads a container's cgroup every moment it runs and keeps the highest memory and CPU time."""

    def __init__(self, container_id: str, root: Path | None = None) -> None:
        self._where = candidates(container_id, root or CGROUP_ROOT)
        self._found: Path | None = None
        self.usage: Usage | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def sample(self) -> None:
        if self._found is None:
            self._found = next((path for path in self._where if path.is_dir()), None)
        if self._found is None:
            return
        reading = read(self._found)
        if reading is not None:
            self.usage = reading if self.usage is None else self.usage.raised_to(reading)

    def _loop(self) -> None:
        wait = FIRST_SAMPLE_SECONDS
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                self.sample()
            self._stop.wait(wait)
            wait = min(wait * 1.5, LAST_SAMPLE_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(5)


@contextlib.contextmanager
def sampling(container_id: str, root: Path | None = None) -> Iterator[Sampler]:
    sampler = Sampler(container_id, root)
    sampler._thread.start()
    try:
        yield sampler
    finally:
        sampler.stop()


_kept = threading.local()


def discard() -> None:
    """Forget what this thread's containers used so far."""
    _kept.usage = None


def note(usage: Usage | None) -> None:
    """Add a container's usage to this thread's: the highest peak, the CPU seconds summed. Only
    containers launched on the calling thread are counted."""
    if usage is not None:
        earlier = getattr(_kept, "usage", None)
        _kept.usage = usage if earlier is None else earlier + usage


def take() -> Usage | None:
    """What this thread's containers used since `discard`, and forget it."""
    found = getattr(_kept, "usage", None)
    _kept.usage = None
    return found

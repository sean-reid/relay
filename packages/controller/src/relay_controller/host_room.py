"""Whether the worker's own volumes have room, which tells a full host from a sandbox that is."""

import os
import shutil
import tempfile
from pathlib import Path

FREE_AGAIN = 0.20
ENTER_BELOW = 0.05


def docker_root() -> Path:
    """Where Docker keeps its data on a worker host."""
    return Path(os.environ.get("RELAY_DATA_MOUNT", "/data")) / "docker"


def free_fraction(*paths: Path) -> float:
    """The smallest share of free space among the volumes under `paths`. A path that does not
    exist is not a volume of this machine and is skipped."""
    found = [1.0]
    for path in paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if usage.total:
            found.append(usage.free / usage.total)
    return min(found)


def room_paths(*extra: Path) -> tuple[Path, ...]:
    """The places that fill on a worker host: `extra`, the temp directory, and Docker's data."""
    return (*extra, Path(tempfile.gettempdir()), docker_root())


def below_release(*paths: Path) -> bool:
    """Whether a volume under `paths` has less free than a hold waits for."""
    return free_fraction(*paths) < FREE_AGAIN


def scarce(*paths: Path) -> bool:
    """Whether a volume under `paths` has under 5 percent free, the bar for reading a Docker
    error's words as a full disk."""
    return free_fraction(*paths) < ENTER_BELOW

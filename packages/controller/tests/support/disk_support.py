"""A disk the tests can fill: the volumes the worker watches report the share set here."""

import shutil
from collections import namedtuple
from pathlib import Path

import pytest

from relay_controller.host_room import docker_root

Usage = namedtuple("Usage", "total used free")
TOTAL = 1000 << 30


class Disk:
    """What `shutil.disk_usage` reports. `free` applies to Docker's data root, or to every path
    when `everywhere`; other paths report plenty."""

    def __init__(self, free: float, everywhere: bool = False, total: int = TOTAL) -> None:
        self.free, self.everywhere, self.total = free, everywhere, total

    def usage(self, path: Path | str) -> Usage:
        mine = self.everywhere or str(path).startswith(str(docker_root()))
        free = int(self.total * (self.free if mine else 0.9))
        return Usage(self.total, self.total - free, free)


def install(monkeypatch: pytest.MonkeyPatch, root: Path, disk: Disk) -> Disk:
    monkeypatch.setenv("RELAY_DATA_MOUNT", str(root))
    monkeypatch.setattr(shutil, "disk_usage", disk.usage)
    return disk

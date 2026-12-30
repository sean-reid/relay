"""A stand-in for docker whose containers write into the folders they were given."""

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_controller import container, sandbox_memory, scratch_watch
from relay_controller.container_start import Finished

MIB = 1 << 20

# What a container does, given the folder behind each of its mounts by the path it has inside.
Behaviour = Callable[[dict[str, Path], list[str]], None]


def write(folder: Path, size: int, name: str = "big") -> None:
    with (folder / name).open("wb") as handle:
        handle.write(b"x" * size)


class Engine:
    """Answers the docker calls of a sandbox. A container does what `behaviour` says; one that
    `stays` then runs until something kills it."""

    def __init__(self) -> None:
        self.behaviour: Behaviour = lambda mounts, argv: None
        self.stays = False
        self.mounts: dict[str, dict[str, Path]] = {}
        self.argv: dict[str, list[str]] = {}
        self.killed: dict[str, threading.Event] = {}

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "info":
            return str(64 << 30)
        if args[0] == "create":
            name = args[args.index("--name") + 1]
            found = {}
            for index, value in enumerate(args):
                if value == "--mount":
                    fields = dict(p.partition("=")[::2] for p in args[index + 1].split(","))
                    found[fields["target"]] = Path(fields["source"])
            self.mounts[name] = found
            self.argv[name] = list(args)
            self.killed[name] = threading.Event()
        if args[0] == "kill":
            self.killed[args[-1]].set()
        return "[]"

    def start(self, name: str, timeout: float, log: Path, limit: int, **kept: Any) -> Finished:
        log.write_bytes(b"")
        self.behaviour(self.mounts[name], self.argv[name])
        if not self.stays:
            return Finished(0)
        if not self.killed[name].wait(30):
            raise AssertionError("the container was never killed")
        return Finished(137)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Engine:
    """Docker replaced, with scratch limits of a few MiB: a sandbox of 1 MiB and 10 entries may
    add 2 MiB or 20 entries to a mount."""
    found = Engine()
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "no-meminfo")
    monkeypatch.setattr(container, "docker", found)
    monkeypatch.setattr(container, "start", found.start)
    monkeypatch.setattr(scratch_watch, "MAX_INSTALLED_BYTES", MIB)
    monkeypatch.setattr(scratch_watch, "MAX_FILES", 1)
    monkeypatch.setattr(scratch_watch, "DISK_RESERVE", 0)
    return found

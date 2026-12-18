"""What the stop-drain tests and the disk tests share: a stop that removes the containers."""

import os
import signal
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine

from relay_controller.checks import LOCAL
from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept
from relay_worker import loop_main

WINDOW = 0.3


class Removal:
    """Stands in for removing the containers: it frees the sandbox call it was holding."""

    def __init__(self) -> None:
        self.calls = 0
        self.released = threading.Event()

    def __call__(self, store: str, instance: str) -> Swept:
        self.calls += 1
        self.released.set()
        return Swept(1, 1, 0)


class Removed:
    """A check runner whose containers are gone once the removal has run."""

    isolated = False

    def __init__(self, removal: Removal) -> None:
        self.removal = removal

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if self.removal.calls:
            raise SandboxError("No such container")
        return LOCAL.execute(definition, tree, log)


@pytest.fixture
def removal(monkeypatch: pytest.MonkeyPatch) -> Removal:
    found = Removal()
    monkeypatch.setattr(loop_main, "remove_instance", found)
    return found


def stop_and_hang(machine: Machine, removal: Removal, ending: Callable[[], None]) -> None:
    def hook(call: dict[str, Any]) -> None:
        os.kill(os.getpid(), signal.SIGINT)
        assert removal.released.wait(10), "the containers were never removed"
        ending()

    machine.after_post = hook


def refused() -> None:
    raise SandboxError("No such container")


def finished() -> None:
    return None

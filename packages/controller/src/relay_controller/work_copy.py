"""Tells a caller where a sandbox put its copy of the tree, while a container has it."""

import copy
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from relay_controller.container import DockerSandbox, Mount
from relay_controller.container_start import Finished

Receive = Callable[[Path | None, Sequence[str]], None]


def told(sandbox: DockerSandbox, receive: Receive) -> DockerSandbox:
    """A sandbox like `sandbox` that calls `receive` with its copy and the paths it discards
    from it as a container starts on the copy, and with None once the container is over."""
    found = copy.copy(sandbox)
    launch = found._launch

    def launched(argv: Sequence[str], mounts: Sequence[Mount], *rest: Any) -> Finished:
        work = next(mount.source for mount in mounts if mount.target == "/work")
        receive(work, found._discard)
        try:
            return launch(argv, mounts, *rest)
        finally:
            receive(None, ())

    found._launch = launched  # type: ignore[method-assign,assignment]
    return found

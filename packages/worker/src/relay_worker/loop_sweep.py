"""Removing what dead attempts left behind while the loop runs."""

from collections.abc import Callable
from datetime import datetime, timedelta

from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept

SWEEP_EVERY = timedelta(minutes=10)


class PeriodicSweep:
    """Calls `remove` when ten minutes have passed since it last ran, and says what it removed.

    The caller asks only where no attempt and no check of this process is in progress, which
    `remove` needs, since it takes this instance's containers that are still being created. A
    Docker error skips the sweep and says nothing: the Docker hold reports an outage. `ready` is
    false until the sweep at the start has been done.
    """

    def __init__(
        self,
        remove: Callable[[], Swept],
        ready: Callable[[], bool],
        say: Callable[[str], None],
        start: datetime,
    ) -> None:
        self._remove = remove
        self._ready = ready
        self._say = say
        self._due = start + SWEEP_EVERY

    def __call__(self, now: datetime) -> None:
        if now < self._due or not self._ready():
            return
        self._due = now + SWEEP_EVERY
        try:
            swept = self._remove()
        except SandboxError:
            return
        if swept.containers or swept.networks:
            self._say(
                f"swept {swept.containers} containers and {swept.networks} networks "
                "left behind while the loop ran"
            )

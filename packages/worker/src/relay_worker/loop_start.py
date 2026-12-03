"""The loop's beats before its first cycle: it says in the heartbeat file and the store, from the
moment it holds the store, which start-up phase it is in."""

import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from relay_controller.heartbeat import Beacon, Heartbeat, boot_id
from relay_controller.heartbeat_limits import QUICK_START_LIMIT
from relay_controller.loop_state import may_beat_early, ran_before


class StartBeats:
    """Call it with the name of each start-up phase just before the phase begins.

    Each call writes the heartbeat file with the longest the phase may take, `limit`, and, through
    `observer`, a beat to the store. Nothing here keeps beating while a phase runs: the host's
    beat timer writes the store's beat from that file for as long as the phase is within its
    limit, so a phase that hangs is no longer beaten for once the limit passes. A heartbeat
    that shows an earlier loop is marked `resumed` when it is written over. When the files show
    an earlier loop whose cutover is gone, it writes nothing and the loop's own start refuses.
    """

    def __init__(
        self,
        root: Path,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        observer: Callable[[Heartbeat], None],
    ) -> None:
        self._beacon = (
            Beacon(
                root,
                clock,
                say,
                os.getpid(),
                started_at=clock(),
                boot=boot_id(),
                resumed=ran_before(root),
                observer=observer,
            )
            if may_beat_early(root)
            else None
        )

    def __call__(self, phase: str, limit: float = QUICK_START_LIMIT) -> None:
        if self._beacon is not None:
            self._beacon.starting(phase, limit)

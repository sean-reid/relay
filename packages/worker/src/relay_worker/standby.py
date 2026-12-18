"""What stands where the loop's gateway would when the loop calls no model."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from relay_controller.scripted import Script
from relay_store.evidence import EvidenceStore
from relay_store.scratch import Scratch
from relay_worker.scripted_attempts import ScriptedAttempts


class Standby:
    """Serves nothing and reads no key; its worker plays `script`. The first answer from Docker
    still runs the sweep the loop deferred, as the gateway's start does."""

    failure: Exception | None = None
    died = False

    def __init__(self, script: Script, before_start: Callable[[], None] | None = None) -> None:
        self._script = script
        self._before_start = before_start
        self._up = False

    def get(self) -> None:
        if not self._up:
            if self._before_start is not None:
                self._before_start()
                self._before_start = None
            self._up = True

    def close(self) -> None:
        """Nothing is served, so nothing closes."""

    def worker(
        self,
        commit: Callable[[Path, str], str],
        scratch: Scratch,
        evidence: EvidenceStore,
        clock: Callable[[], datetime],
    ) -> ScriptedAttempts:
        return ScriptedAttempts(self._script, commit, scratch, evidence, clock)

    def month_spent(self, month: str, before_start: int) -> int:
        return before_start

    def month_settled(self, month: str, before_start: int) -> int:
        return before_start

    @property
    def started(self) -> bool:
        return self._up

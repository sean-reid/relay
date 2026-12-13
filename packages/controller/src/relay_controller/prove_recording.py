"""Hands each check of a proof to a runner and keeps what the runner reported."""

import time
from pathlib import Path

from relay_controller.check_result import Executed
from relay_controller.checks import CheckRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome


class Recording:
    """Hands each check to `runner` and keeps what it reported and how long it took."""

    def __init__(self, runner: CheckRunner) -> None:
        self._runner = runner
        self.seen: dict[str, tuple[Executed, float]] = {}
        self.notes: dict[str, str] = {}

    def found_incomplete(self, check_id: str, note: str) -> None:
        self.notes.setdefault(check_id, note)

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        started = time.monotonic()
        result = self._runner.execute(definition, tree, log)
        self.seen.setdefault(definition.id, (Executed(*result), time.monotonic() - started))
        return result

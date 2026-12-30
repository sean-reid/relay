"""The replay settings of a check, which its process reads from the environment."""

import contextlib
import json
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path

from relay_controller.evidence_pytest_config import Reading
from relay_domain.acceptance import CheckDefinition

NORMALIZE = "RELAY_NORMALIZE"
KNOWN_DIFFS = "RELAY_KNOWN_DIFFS"


_ACTIVE: ContextVar[tuple[Reading, Path] | None] = ContextVar("relay_pytest_reading", default=None)


@contextlib.contextmanager
def with_plugin(read: Reading, tree: Path) -> Iterator[None]:
    """Run a check whose runner takes the plugin's variables from `replay_variables`."""
    with read.written_out():
        token = _ACTIVE.set((read, tree))
        try:
            yield
        finally:
            _ACTIVE.reset(token)


def replay_variables(definition: CheckDefinition, isolated: bool = False) -> dict[str, str]:
    """The JSON lists of the check's `normalize` and `known_diffs`, for the ones it has, and the
    variables of the pytest plugin when a run is waiting for them."""
    found = {NORMALIZE: definition.normalize, KNOWN_DIFFS: definition.known_diffs}
    lists = {name: json.dumps(list(patterns)) for name, patterns in found.items() if patterns}
    active = _ACTIVE.get()
    return lists | (active[0].variables(active[1], isolated) if active else {})

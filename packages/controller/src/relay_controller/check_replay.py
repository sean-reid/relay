"""The replay settings of a check, which its process reads from the environment."""

import contextlib
import json
from collections.abc import Iterator, Mapping
from contextvars import ContextVar

from relay_domain.acceptance import CheckDefinition

NORMALIZE = "RELAY_NORMALIZE"
KNOWN_DIFFS = "RELAY_KNOWN_DIFFS"


_EXTRA: ContextVar[Mapping[str, str] | None] = ContextVar("relay_check_variables", default=None)


@contextlib.contextmanager
def also_set(variables: Mapping[str, str]) -> Iterator[None]:
    """Run a check with `variables` in its environment, whichever runner starts it."""
    token = _EXTRA.set(dict(variables))
    try:
        yield
    finally:
        _EXTRA.reset(token)


def replay_variables(definition: CheckDefinition) -> dict[str, str]:
    """The JSON lists of the check's `normalize` and `known_diffs`, for the ones it has, and the
    variables set by `also_set`."""
    found = {NORMALIZE: definition.normalize, KNOWN_DIFFS: definition.known_diffs}
    lists = {name: json.dumps(list(patterns)) for name, patterns in found.items() if patterns}
    return lists | dict(_EXTRA.get() or {})

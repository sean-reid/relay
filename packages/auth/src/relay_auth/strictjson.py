"""JSON from outside the process: strict UTF-8, no repeated members, no NaN or Infinity."""

import json
from typing import Any


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise ValueError("duplicate member")
    return dict(pairs)


def _refuse_constant(name: str) -> Any:
    raise ValueError(name)


def loads(raw: bytes) -> Any:
    """Parse raw as JSON; raises ValueError, or RecursionError for absurd nesting."""
    return json.loads(
        raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_refuse_constant
    )

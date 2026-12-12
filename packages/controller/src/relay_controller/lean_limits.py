"""The compile limits a candidate's Lean source may set for itself with `set_option`.

A candidate that raises a limit makes the build run until the check's timeout, inside the
container's memory. The source is read before any container starts, comments and string literals
left out. A proof may set each limit up to its ceiling and no higher; a name that is not the
operand of a `set_option` is refused, since it can only be there to set the option another way.
Lean code that builds the option at run time is not recognised.
"""

from collections.abc import Sequence

from relay_controller.lean_scan import live_tokens

CEILINGS = {
    "maxHeartbeats": 10_000_000,
    "synthInstance.maxHeartbeats": 10_000_000,
    "maxRecDepth": 200_000,
    "synthInstance.maxSize": 2_000_000,
}
NAMES = frozenset({"maxHeartbeats", "maxRecDepth", "synthInstance"})
MARKS = ("«", "»")


def _ceiling(name: str) -> tuple[str, int] | None:
    for known, ceiling in sorted(CEILINGS.items(), key=lambda item: -len(item[0])):
        if name == known or name.endswith("." + known):
            return known, ceiling
    return None


def _value(token: str) -> int | None:
    try:
        return int(token.replace("_", ""), 0)
    except ValueError:
        return None


def _operand(tokens: Sequence[str], at: int) -> tuple[str, int]:
    """The dotted name that starts at `at`, and the index after it."""
    parts: list[str] = []
    while at < len(tokens):
        token = tokens[at]
        if token in MARKS:
            at += 1
        elif token == "." and parts and parts[-1] != ".":
            parts.append(".")
            at += 1
        elif token[0].isalpha() or token[0] == "_":
            if parts and parts[-1] != ".":
                break
            parts.append(token)
            at += 1
        else:
            break
    return "".join(parts), at


def refusal(text: str) -> str | None:
    """The reason `text` is refused, naming the option, its value and the ceiling, or None."""
    tokens = list(live_tokens(text))
    named: set[int] = set()
    for at, token in enumerate(tokens):
        if token != "set_option":
            continue
        name, end = _operand(tokens, at + 1)
        named.update(range(at + 1, end))
        found = _ceiling(name)
        if found is None:
            continue
        known, ceiling = found
        written = tokens[end] if end < len(tokens) else ""
        value = _value(written)
        if value is None and written[:1].isdigit():
            return f"sets {known} to {written}, which is not a whole number"
        if value is not None and value > ceiling:
            return f"sets {known} to {value}, above the limit of {ceiling}"
    for at, token in enumerate(tokens):
        if token in NAMES and at not in named:
            return f"names {token} outside a set_option"
    return None

"""The compile limits a candidate's Lean source may set for itself with `set_option`.

A candidate that raises a limit makes the build run until the check's timeout, inside the
container's memory. The source is read before any container starts, comments and string literals
left out. A proof may set each limit up to its ceiling and no higher, with a number literal for
the value; a name that is not the operand of a `set_option` is refused, since it can only be
there to set the option another way.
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
QUOTES = ("«", "»")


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


def _plain(token: str) -> str:
    return token.removeprefix(QUOTES[0]).removesuffix(QUOTES[1])


def _operand(tokens: Sequence[str], at: int) -> tuple[str, int]:
    """The dotted name that starts at `at`, and the index after it."""
    parts: list[str] = []
    while at < len(tokens):
        token = tokens[at]
        if token == "." and parts and parts[-1] != ".":
            parts.append(".")
        elif token[0].isalpha() or token[0] in "_«":
            if parts and parts[-1] != ".":
                break
            parts.append(_plain(token))
        else:
            break
        at += 1
    return "".join(parts), at


def _advice(name: str) -> str:
    options = [known for known in CEILINGS if known == name or known.startswith(name + ".")]
    return "use " + " or ".join(
        f"set_option {known} N in with N at or below {CEILINGS[known]}" for known in options
    )


def refusal(text: str) -> str | None:
    """The reason `text` is refused, naming the option, its value and the ceiling, or None."""
    found = list(live_tokens(text))
    tokens = [token for token, _ in found]
    named: set[int] = set()
    for at, token in enumerate(tokens):
        if token != "set_option":
            continue
        name, end = _operand(tokens, at + 1)
        named.update(range(at + 1, end))
        limit = _ceiling(name)
        if limit is None:
            continue
        known, ceiling = limit
        value = _value(tokens[end]) if end < len(tokens) else None
        if value is None:
            return f"sets {known} to something other than a number literal"
        if value > ceiling:
            return f"sets {known} to {value}, above the limit of {ceiling}"
    for at, token in enumerate(tokens):
        if _plain(token) in NAMES and at not in named:
            line = text.count("\n", 0, found[at][1]) + 1
            return f"names {_plain(token)} on line {line} outside a set_option; {_advice(_plain(token))}"
    return None

"""What a candidate Lean proof may ask of the compiler.

The container's memory and the build step's timeout are the real limits. This reads the proof's
text, comments and strings left out, and refuses `set_option` lines that remove Lean's own
limits or raise them far past what the accepted proofs need, so a wasteful proof is turned back
before a compile that could run for the whole timeout. A macro can still set an option without
the text showing it; that is left to the container.
"""

import re

from relay_domain.lean_source import strip_comments

MAX_PROOF_BYTES = 1 << 20
CEILINGS = {
    "maxHeartbeats": 4_000_000,
    "synthInstance.maxHeartbeats": 4_000_000,
    "maxRecDepth": 100_000,
    "synthInstance.maxSize": 1_000_000,
}
UNLIMITED_AT_ZERO = frozenset({"maxHeartbeats", "synthInstance.maxHeartbeats", "maxRecDepth"})
HUGE = 10**40
MAX_DIGITS = 40
MAX_SHOWN = 24

PART = r"(?:«[^»\n]{1,128}»|[^\s«».]{1,128})"
NUMERAL = (
    r"0[xX](?P<hex>[0-9a-fA-F_]*)|0[bB](?P<bin>[01_]*)|0[oO](?P<oct>[0-7_]*)|(?P<dec>[0-9][0-9_]*)"
)
SET_OPTION = re.compile(
    rf"(?<![\w.'!?])set_option\s+(?P<name>{PART}(?:\.{PART})*)\s+(?P<value>{NUMERAL})"
)
BASES = {"hex": 16, "bin": 2, "oct": 8, "dec": 10}


def note() -> str:
    """One sentence that tells a worker the limits `refusal` and the size check enforce."""
    asks = ", ".join(
        f"{name} ({'0 or ' if name in UNLIMITED_AT_ZERO else ''}over {ceiling})"
        for name, ceiling in CEILINGS.items()
    )
    return f"A file over {MAX_PROOF_BYTES} bytes, or a set_option of {asks}, is refused before it compiles."


def _name(written: str) -> str:
    return ".".join(part.strip("«»") for part in re.findall(PART, written))


def _number(match: re.Match[str]) -> int | None:
    group = next(key for key in BASES if match.group(key) is not None)
    digits = match.group(group).replace("_", "")
    if not digits:
        return None
    digits = digits.lstrip("0")
    if not digits:
        return 0
    return int(digits, BASES[group]) if len(digits) <= MAX_DIGITS else HUGE


def refusal(source: str, path: str) -> str | None:
    """The line that tells a worker why `source` asks too much of the compiler, or None.

    Only the first such `set_option` is named. The scan reads the text once.
    """
    text = strip_comments(source)
    for found in SET_OPTION.finditer(text):
        name = _name(found.group("name"))
        ceiling = CEILINGS.get(name)
        if ceiling is None:
            continue
        value = _number(found)
        if value is None:
            continue
        line = text.count("\n", 0, found.start()) + 1
        written = found.group("value")
        if len(written) > MAX_SHOWN:
            written = f"{written[:MAX_SHOWN]}..."
        shown = f"{path} line {line}: set_option {name} {written}"
        if value == 0 and name in UNLIMITED_AT_ZERO:
            return f"{shown} removes the limit; the most a proof may set is {ceiling}"
        if value > ceiling:
            return f"{shown} is above the limit of {ceiling}"
    return None

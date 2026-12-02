"""The note on a pull request for decisions a worker flagged and the checks passed anyway."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from relay_domain.conventional import markdown, usable

MAX_FLAGS = 5
MAX_FLAG_CHARS = 300
HEADING = "The worker flagged these decisions; the checks passed anyway:"


@dataclass(frozen=True)
class Flag:
    summary: str
    rationale: str


def clipped(text: str, limit: int) -> str:
    """One line of `text`, cut at a word to at most `limit` characters, with an ellipsis."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    return line[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def flags_of(result: Mapping[str, Any]) -> list[Flag]:
    return [Flag(item["summary"], item["rationale"]) for item in result.get("flagged") or []]


def _part(text: str) -> str:
    return markdown(clipped(text, MAX_FLAG_CHARS)) if usable(text) else "not shown"


def note(flags: Iterable[Flag]) -> list[str]:
    """The lines of the note, or none when nothing was flagged. At most `MAX_FLAGS` are listed."""
    found = list(flags)
    if not found:
        return []
    lines = [HEADING]
    lines += [f"- {_part(flag.summary)} ({_part(flag.rationale)})" for flag in found[:MAX_FLAGS]]
    if len(found) > MAX_FLAGS:
        lines.append(f"and {len(found) - MAX_FLAGS} more")
    return lines

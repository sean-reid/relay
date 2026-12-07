"""The sentences on a pull request for decisions a worker flagged and the checks passed anyway."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from relay_domain.conventional import cleaned, prose, usable
from relay_publish.scrub import without_credentials

MAX_LISTED = 10
MAX_FLAG_CHARS = 300


@dataclass(frozen=True)
class Flag:
    summary: str
    rationale: str
    task: str = ""


def clipped(text: str, limit: int) -> str:
    """One line of `text`, cut at a word to at most `limit` characters, with an ellipsis."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    return line[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def screened(text: str, owner: bool = False, lines: bool = False) -> str:
    """`text` with control characters and credentials gone, before it is cut or escaped, so a
    credential cut in half by a limit cannot get through. It is one line unless `lines` is set.

    `owner` is for text the owner wrote, which keeps "bearer" as a word.
    """
    clean = cleaned(text)
    return without_credentials(clean if lines else " ".join(clean.split()), owner)


def flags_of(result: Mapping[str, Any], task: str = "") -> list[Flag]:
    return [Flag(item["summary"], item["rationale"], task) for item in result.get("flagged") or []]


def capped[T](items: Sequence[T], line: Callable[[T], str], noun: str) -> list[str]:
    """A line for each of the first `MAX_LISTED` items, then one saying how many more the record holds."""
    lines = [line(item) for item in items[:MAX_LISTED]]
    if len(items) > MAX_LISTED:
        lines.append(f"{len(items) - MAX_LISTED} more {noun} are in the full record.")
    return lines


def _part(text: str) -> str:
    shown = prose(clipped(screened(text), MAX_FLAG_CHARS)) if usable(text) else "not shown"
    return shown if shown.endswith((".", "!", "?")) else shown + "."


def _sentence(flag: Flag) -> str:
    who = f"On task {flag.task}, the worker" if flag.task else "The worker"
    return f"{who} flagged a decision: {_part(flag.summary)} Its reason: {_part(flag.rationale)}"


def sentences(flags: Iterable[Flag]) -> list[str]:
    """One sentence for each flagged decision, or none when nothing was flagged."""
    return capped(list(flags), _sentence, "flagged decisions")

"""Options a question lists inline in its text, lifted into the choices the owner can tap."""

import re
from collections.abc import Callable
from itertools import pairwise

from relay_domain.questions import MAX_CHOICES, AskedQuestion

LABEL_LIMIT = 80
MIN_OPTIONS = 2
_CODE = re.compile(r"(`+)[\s\S]*?\1")
_LETTERS = "abcdefghijklmnopqrstuvwxyz"
_ABBREVIATIONS = frozenset({"e.g", "i.e", "vs", "etc", "cf"})
_OPENING = "0123456789([{"
_PAUSES = ",;:("


def _letter(found: str) -> int:
    return _LETTERS.index(found)


def _number(found: str) -> int:
    return int(found) - 1


_STYLES: tuple[tuple[re.Pattern[str], Callable[[str], int]], ...] = (
    (re.compile(r"(?<!\S)\(([a-z])\)(?=\s)"), _letter),
    (re.compile(r"(?<!\S)([a-z])\)(?=\s)"), _letter),
    (re.compile(r"(?<!\S)\(([0-9]{1,3})\)(?=\s)"), _number),
    (re.compile(r"(?<!\S)([0-9]{1,3})\.(?=\s)"), _number),
    (re.compile(r"(?<!\S)([0-9]{1,3})\)(?=\s)"), _number),
)


def _unquoted(text: str) -> str:
    return _CODE.sub(lambda code: " " * len(code.group()), text)


def _marks(
    pattern: re.Pattern[str], position: Callable[[str], int], seen: str
) -> list[re.Match[str]]:
    found = list(pattern.finditer(seen))
    ordered = [position(m.group(1)) for m in found] == list(range(len(found)))
    return found if ordered and MIN_OPTIONS <= len(found) <= MAX_CHOICES else []


def _sentence_end(words: str) -> int:
    for found in re.finditer(r"[.?!](?= |$)", words):
        after = words[found.end() :].lstrip()
        abbreviation = words[: found.start()].rsplit(" ", 1)[-1].lower() in _ABBREVIATIONS
        if not abbreviation and (not after or after[0].isupper() or after[0] in _OPENING):
            return found.end()
    return len(words)


def _label(option: str) -> str:
    words = " ".join(option.split())
    marker, _, body = words.partition(" ")
    end = _sentence_end(body)
    first = body[:end].rstrip(".")
    if len(marker) + 1 + len(first) <= LABEL_LIMIT:
        return f"{marker} {first}"
    for stop in range(min(LABEL_LIMIT, len(words) - 1), 0, -1):
        prefix = words[:stop].rstrip()
        if words[stop] in _PAUSES and len(prefix) <= LABEL_LIMIT and len(prefix.split()) > 3:
            return prefix
    room = LABEL_LIMIT - 1
    cut = words[:room]
    if words[room] != " " and " " in cut.partition(" ")[2]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "\u2026"


def lift_options(text: str) -> tuple[str, tuple[str, ...]]:
    """The text with each inline option on its own line, and a choice for each option.

    A text that does not list two to six options in order from the first marker comes back as it
    was, with no choices.
    """
    seen = _unquoted(text)
    lists = [found for pattern, position in _STYLES if (found := _marks(pattern, position, seen))]
    if len(lists) != 1:
        return text, ()
    found = lists[0]
    bounds = [m.start() for m in found] + [len(text)]
    options = [text[start:end].strip() for start, end in pairwise(bounds)]
    if any(len(option.split(maxsplit=1)) < MIN_OPTIONS for option in options):
        return text, ()
    lead = text[: bounds[0]].rstrip()
    return "\n".join([lead, *options] if lead else options), tuple(_label(o) for o in options)


def lifted(asked: AskedQuestion) -> AskedQuestion:
    """The question with its inline options as choices, unless it already has choices."""
    if asked.choices:
        return asked
    text, choices = lift_options(asked.text)
    return asked.model_copy(update={"text": text, "choices": choices}) if choices else asked

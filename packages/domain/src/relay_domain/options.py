"""Options a question lists inline in its text, lifted into the choices the owner can tap.

The dashboard's `questions/options.ts` implements the same rules; both read
`fixtures/question-options.json`.
"""

import re
import unicodedata
from collections.abc import Callable
from itertools import pairwise

from relay_domain.questions import MAX_CHOICES, MAX_TEXT, AskedQuestion

LABEL_LIMIT = 80
MIN_OPTIONS = 2
WHITESPACE = " \t\r\n\f\v\u00a0"
_WS = r"[ \t\r\n\f\v\u00a0]"
_SPLIT = re.compile(_WS + "+")
_BLANK = re.compile(r"\n[ \t\r\f\v\u00a0]*\n")
_SENTENCE_END = re.compile(r"[.?!](?=" + _WS + r"|$)")
_CODE = re.compile(r"(`+)[\s\S]*?\1")
_CODE_MASK = "\x01"
_LETTERS = "abcdefghijklmnopqrstuvwxyz"
_ABBREVIATIONS = frozenset({"e.g", "i.e", "vs", "etc", "cf"})
_OPENING = "0123456789([{"
_STOPS = ".:?!;"


def _letter(found: str) -> int:
    return _LETTERS.index(found)


def _number(found: str) -> int:
    return int(found) - 1


def _marker(body: str) -> re.Pattern[str]:
    return re.compile(r"(?<![^ \t\r\n\f\v\u00a0])" + body + "(?=" + _WS + ")")


_STYLES: tuple[tuple[re.Pattern[str], Callable[[str], int]], ...] = (
    (_marker(r"\(([a-z])\)"), _letter),
    (_marker(r"([a-z])\)"), _letter),
    (_marker(r"\(([0-9]{1,3})\)"), _number),
    (_marker(r"([0-9]{1,3})\."), _number),
    (_marker(r"([0-9]{1,3})\)"), _number),
)


def _norm(text: str) -> str:
    return " ".join(word for word in _SPLIT.split(text) if word)


def _content(body: str) -> bool:
    return any(c not in WHITESPACE and unicodedata.category(c)[0] != "P" for c in body)


def _upper(char: str) -> bool:
    return unicodedata.category(char) == "Lu"


def _opens(seen: str, start: int) -> bool:
    """Whether a marker at `start` begins the text, begins a line, or follows a sentence stop."""
    before = seen[:start]
    if before.rsplit("\n", 1)[-1].strip(WHITESPACE) == "":
        return True
    return before.rstrip(WHITESPACE)[-1] in _STOPS


def _marks(
    pattern: re.Pattern[str], position: Callable[[str], int], seen: str
) -> list[re.Match[str]]:
    found = list(pattern.finditer(seen))
    ordered = [position(m.group(1)) for m in found] == list(range(len(found)))
    fits = MIN_OPTIONS <= len(found) <= MAX_CHOICES
    return found if ordered and fits and _opens(seen, found[0].start()) else []


def _ends(text: str) -> list[int]:
    """Where each sentence of `text` ends, just after its `.`, `?` or `!`."""
    found = []
    for stop in _SENTENCE_END.finditer(text):
        word = _SPLIT.split(text[: stop.start()])[-1].lower()
        after = text[stop.end() :].lstrip(WHITESPACE)
        if word not in _ABBREVIATIONS and (not after or _upper(after[0]) or after[0] in _OPENING):
            found.append(stop.end())
    return found


def _closing(option: str) -> tuple[str, str]:
    """The last option and what follows it: text after a blank line, or a final question."""
    blank = _BLANK.search(option)
    if blank:
        return option[: blank.start()].strip(WHITESPACE), option[blank.end() :].strip(WHITESPACE)
    marker = _SPLIT.search(option)
    base = marker.end() if marker else len(option)
    ends = [base + end for end in _ends(option[base:])]
    if option.endswith("?") and len(ends) > 1 and ends[-1] == len(option):
        return option[: ends[-2]].strip(WHITESPACE), option[ends[-2] :].strip(WHITESPACE)
    return option, ""


def _pause(line: str, at: int) -> bool:
    if line[at] in ",;:":
        return line[at + 1 : at + 2] == " "
    return line[at] == "(" and line[at - 1] == " "


def _label(line: str) -> str:
    """The choice for an option line: its first sentence, else up to a pause, else a cut."""
    marker, _, body = line.partition(" ")
    ends = _ends(body)
    first = body[: ends[0] if ends else len(body)].rstrip(".").rstrip(" ")
    if _content(first) and len(marker) + 1 + len(first) <= LABEL_LIMIT:
        return f"{marker} {first}"
    if len(line) <= LABEL_LIMIT:
        return line
    for at in range(LABEL_LIMIT, 0, -1):
        prefix = line[:at].rstrip(" ")
        if _pause(line, at) and len(prefix.split(" ")) > 3:
            return prefix
    room = LABEL_LIMIT - 1
    cut = line[:room]
    if line[room] != " " and " " in cut.partition(" ")[2]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "\u2026"


def lift_options(text: str) -> tuple[str, tuple[str, ...]]:
    """The text with each inline option on its own line, and a choice for each option.

    A text that does not list two to six options in order from the first marker comes back as it
    was, with no choices. Whitespace inside an option collapses to single spaces, and a closing
    part (after a blank line, or a final question) follows the options after a blank line.
    """
    seen = _CODE.sub(lambda code: _CODE_MASK * len(code.group()), text)
    lists = [found for pattern, position in _STYLES if (found := _marks(pattern, position, seen))]
    if len(lists) != 1:
        return text, ()
    starts = [m.start() for m in lists[0]]
    raw = [text[start:end].strip(WHITESPACE) for start, end in pairwise([*starts, len(text)])]
    last, closing = _closing(raw[-1])
    lines = [_norm(option) for option in [*raw[:-1], last]]
    if not all(_content(line.partition(" ")[2]) for line in lines):
        return text, ()
    lead = text[: starts[0]].rstrip(WHITESPACE)
    parts = [*([lead] if lead else []), *lines, *(["", closing] if closing else [])]
    lifted_text = "\n".join(parts)
    if len(lifted_text) > MAX_TEXT:
        return text, ()
    return lifted_text, tuple(_label(line) for line in lines)


def lifted(asked: AskedQuestion) -> AskedQuestion:
    """The question with its inline options as choices, unless it already has choices."""
    if asked.choices:
        return asked
    text, choices = lift_options(asked.text)
    return asked.model_copy(update={"text": text, "choices": choices}) if choices else asked

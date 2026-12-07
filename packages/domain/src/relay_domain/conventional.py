"""Conventional Commit subjects for the commits and pull requests a run produces."""

import re
import string
import unicodedata
from enum import StrEnum
from typing import NamedTuple

MAX_SUBJECT = 72
MAX_DESCRIPTION = 500
MIN_ROOM = 20
_TRAILING = " \t.,;:!?-_/"
_PLAIN_LINKS = re.compile(r"#(?=\d)|@(?=\w)|GH-(?=\d)", re.IGNORECASE)
_SHORTCODE = re.compile(r":([\w+-]+):")
_TITLE = re.compile(
    r"(?:feat|fix|security|deps|chore|docs|test|refactor|perf|ci|build|style|revert)"
    r"(?:\([a-z0-9._/-]+\))?!?: (?=\S)"
)
_PUNCTUATION = frozenset(string.punctuation)
_ENTITY = re.compile(r"#|\w+;")
_SCHEME = re.compile(r"(?i)\b(?:https?|ftp)$")
_WWW = re.compile(r"(?i)(?<![\w.])www$")
_LEADING = re.compile(r"^(?:[\s:;,!?>]|[*-](?=\s))+")
_INVISIBLE = (
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x180B, 0x180D),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0xE0100, 0xE01EF),
)
REFUSED_NAMES = (
    "anthropic",
    "claude",
    "openai",
    "chatgpt",
    "gpt",
    "gemini",
    "copilot",
    "codex",
    "llama",
    "deepseek",
    "qwen",
    "grok",
)
_REFUSED = re.compile(
    r"\b(?:" + "|".join(REFUSED_NAMES) + r")\b"
    r"|\b(?:co-authored-by|signed-off-by|reviewed-by|generated\s+(?:with|by))\b"
    "|[\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff"
    "\U0001f000-\U0001faff]",
    re.IGNORECASE,
)


def title_problem(text: str) -> str | None:
    """Why `text` cannot be the title of a pull request, or None: one line, a Conventional Commit
    subject with a type the pull request check accepts, and at most `MAX_SUBJECT` characters."""
    if "\n" in text or "\r" in text:
        return "is more than one line"
    if text != text.strip() or cleaned(text) != text:
        return "has a leading or trailing space or a control character"
    if len(text) > MAX_SUBJECT:
        return f"is {len(text)} characters, over the limit of {MAX_SUBJECT}"
    found = _TITLE.match(text)
    if found is None:
        return "is not a Conventional Commit subject such as 'feat: add the parser'"
    if not any(char.isalnum() for char in text[found.end() :]):
        return "has no words after the colon"
    return None


def description_problem(text: str) -> str | None:
    """Why `text` cannot be the description of a pull request, or None: some words, no control
    character but a line break or a tab, and at most `MAX_DESCRIPTION` characters."""
    if not any(char.isalnum() for char in text):
        return "has no words"
    if any(_dropped(char) and char not in "\n\r\t" for char in text):
        return "has a control character"
    if len(text) > MAX_DESCRIPTION:
        return f"is {len(text)} characters, over the limit of {MAX_DESCRIPTION}"
    return None


def refused(text: str) -> bool:
    """Whether model-written text carries a trailer, an emoji, or the name of an AI vendor,
    product, or model family, and so is not used in a subject, a title, or a body."""
    return _REFUSED.search(text) is not None


class ChangeType(StrEnum):
    FEAT = "feat"
    FIX = "fix"
    DOCS = "docs"
    REFACTOR = "refactor"
    TEST = "test"
    CHORE = "chore"


def shared_type(types: list[ChangeType]) -> ChangeType:
    """The one type every task shares, or feat when they differ."""
    return types[0] if types and len(set(types)) == 1 else ChangeType.FEAT


def _dropped(char: str) -> bool:
    code = ord(char)
    return unicodedata.category(char) in ("Cc", "Cf") or any(
        low <= code <= high for low, high in _INVISIBLE
    )


def cleaned(text: str) -> str:
    """`text` without control or format characters or the invisible fillers and selectors that
    pass as letters, line by line. Other combining marks, such as an accent, stay."""
    lines = text.replace("\t", " ").splitlines()
    return "\n".join("".join(char for char in line if not _dropped(char)) for line in lines)


def usable(text: str) -> bool:
    """Whether model-written text has words and nothing `refused`, as given and as it would be
    emitted once `plain` has removed what it removes."""
    clean = cleaned(text)
    return (
        any(char.isalnum() for char in clean) and not refused(clean) and not refused(plain(clean))
    )


def markdown(text: str) -> str:
    """One line of text for markdown: every ASCII punctuation character is backslash-escaped,
    so nothing in it becomes a link, a mention, an emoji, markup, or a block."""
    line = " ".join(cleaned(text).split())
    return "".join("\\" + char if char in _PUNCTUATION else char for char in line)


def _escaped_at(line: str, index: int) -> bool:
    """Whether the character at `index` of a line needs a backslash to stay plain text."""
    char = line[index]
    before, after = line[:index], line[index + 1 :]
    if char in "\\`*<~$":
        return True
    if char == "_":
        return not (before[-1:].isalnum() and after[:1].isalnum())
    if char == "&":
        return _ENTITY.match(after) is not None
    if char == "]":
        return after[:1] in ("(", "[", ":")
    if char == ":":
        return after.startswith("//") and _SCHEME.search(before) is not None
    if char == ".":
        return (before.isdigit() and after[:1] in ("", " ")) or _WWW.search(before) is not None
    if char == ")":
        return before.isdigit() and after[:1] in ("", " ")
    return index == 0 and char in "#>+-=["


def prose(text: str) -> str:
    """One line of text for markdown, with a backslash only before what would otherwise act as
    markup: emphasis, code, a link, an entity, raw html, math, a block opener at the start, or a
    bare link. References, mentions and emoji shortcodes are dropped as `plain` drops them."""
    line = plain(cleaned(text))
    return "".join("\\" + char if _escaped_at(line, i) else char for i, char in enumerate(line))


def plain(text: str) -> str:
    """One line of text for a title or a subject: a reference, a mention, and the colons of a
    shortcode are dropped, with no backslash added. Dropping one can join the pieces of another,
    so it repeats until the text stops changing."""
    line = text
    while True:
        shorter = _SHORTCODE.sub(r"\1", _PLAIN_LINKS.sub("", line))
        if shorter == line:
            return " ".join(line.split())
        line = shorter


def description(text: str, room: int) -> str:
    """The first non-blank line of `text` as a lower-case clause of at most `room` characters.

    Control and format characters are dropped, leading separators and trailing punctuation are stripped, and
    the cut falls on a word boundary. A first word with a capital inside it, such as an acronym,
    keeps its case. Empty when no word character is left.
    """
    first = next((line for line in cleaned(text).splitlines() if line.strip()), "")
    line = _LEADING.sub("", plain(first))
    if len(line) > room:
        cut = line[: room + 1]
        line = cut.rsplit(" ", 1)[0] if " " in cut else line[:room]
    line = line.rstrip(_TRAILING)
    if not any(char.isalnum() for char in line):
        return ""
    first_word, _, rest = line.partition(" ")
    if first_word[1:].islower() or len(first_word) == 1:
        line = first_word[:1].lower() + first_word[1:] + (" " + rest if rest else "")
    return line


def prefix(change: ChangeType, scope: str | None = None) -> str:
    """`type(scope): `, or `type: ` when the scope would leave under `MIN_ROOM` characters."""
    if scope and MAX_SUBJECT - len(f"{change.value}({scope}): ") >= MIN_ROOM:
        return f"{change.value}({scope}): "
    return f"{change.value}: "


def subject(change: ChangeType, text: str, scope: str | None = None) -> str | None:
    """`type(scope): description` within `MAX_SUBJECT`, or None when `text` leaves no words."""
    lead = prefix(change, scope)
    found = description(text, MAX_SUBJECT - len(lead))
    return lead + found if found else None


class Source(StrEnum):
    SUBJECT = "subject"
    SUMMARY = "summary"
    GOAL = "goal"
    NEUTRAL = "neutral"


class Choice(NamedTuple):
    subject: str
    source: Source
    replaced: bool


def choose(
    change: ChangeType,
    scope: str | None,
    *,
    subject_text: str | None,
    summary: str,
    goal: str,
    neutral: str,
) -> Choice:
    """The subject from the worker's own subject, its summary, the task goal, or `neutral`, in
    that order, and which one it came from.

    Nothing `refused` matches is ever emitted: worker text is skipped when it is refused as given
    or in the words it would produce, and when it has no words. The goal is the owner's and is
    cleaned but not filtered. `replaced` says a candidate from the worker was passed over because
    it was refused.
    """
    replaced = False
    lead = prefix(change, scope)
    for source, text in ((Source.SUBJECT, subject_text or ""), (Source.SUMMARY, summary)):
        words = description(text, MAX_SUBJECT - len(lead))
        if refused(cleaned(text)) or refused(plain(cleaned(text))) or refused(words):
            replaced = True
        elif words:
            return Choice(lead + words, source, replaced)
    if found := subject(change, goal, scope):
        return Choice(found, Source.GOAL, replaced)
    fallback = subject(change, neutral, scope) or f"{change.value}: changes"
    return Choice(fallback, Source.NEUTRAL, replaced)

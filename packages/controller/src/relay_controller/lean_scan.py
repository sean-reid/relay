"""The live tokens of Lean source, with comments and string literals left out.

Code inside the braces of an interpolated string (`s!`, `m!`, `f!` and any other word ending in
`!` directly before the quote) is live and is scanned. A string of another kind that is
interpolated by its command is read as plain text.
"""

import re
from collections.abc import Generator, Iterator

_WORD = re.compile(r"[^\W\d][\w'!?]*")
_NUMBER = re.compile(r"0[xXbBoO][0-9a-fA-F_]+|[0-9][0-9_]*(?:\.[0-9_]+)?(?:[eE][+-]?[0-9]+)?")
_RAW = re.compile(r'r(#*)"')
_CHAR = re.compile(r"'(?:\\(?:x[0-9a-fA-F]{2}|u\{?[0-9a-fA-F]+\}?|.)|[^\\'])'")

Walk = Generator[tuple[str, int], None, int]


def _skip_string(text: str, at: int) -> int:
    """The index after the string literal whose opening quote is at `at`."""
    at += 1
    while at < len(text):
        if text[at] == "\\":
            at += 2
        elif text[at] == '"':
            return at + 1
        else:
            at += 1
    return len(text)


def _skip_raw(text: str, at: int, hashes: str) -> int:
    """The index after the raw string literal whose opening quote ends just before `at`."""
    end = text.find('"' + hashes, at)
    return len(text) if end < 0 else end + 1 + len(hashes)


def _interpolated(text: str, at: int) -> Walk:
    """The tokens of the code in the braces of the string whose opening quote is at `at`, and
    the index after the string."""
    at += 1
    while at < len(text):
        if text[at] == "\\":
            at += 2
        elif text[at] == '"':
            return at + 1
        elif text[at] == "{":
            at = yield from _walk(text, at + 1, True)
        else:
            at += 1
    return len(text)


def _walk(text: str, at: int, nested: bool = False) -> Walk:
    """The live tokens from `at` with their offsets, and the index where the walk stopped: the
    end of `text`, or just past the brace that closes an interpolation when `nested`."""
    depth = 0
    braces = 0
    while at < len(text):
        pair = text[at : at + 2]
        if depth:
            if pair == "/-":
                depth += 1
                at += 2
            elif pair == "-/":
                depth -= 1
                at += 2
            else:
                at += 1
        elif pair == "--":
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
        elif pair == "/-":
            depth = 1
            at += 3 if text[at + 2 : at + 3] in ("-", "!") else 2
        elif text[at] == '"':
            at = _skip_string(text, at)
        elif raw := _RAW.match(text, at):
            at = _skip_raw(text, raw.end(), raw.group(1))
        elif found := _CHAR.match(text, at):
            at = found.end()
        elif text[at] == "«":
            end = text.find("»", at)
            end = len(text) if end < 0 else end + 1
            yield text[at:end], at
            at = end
        elif word := _WORD.match(text, at):
            yield word.group(), at
            at = word.end()
            if word.group().endswith("!") and text[at : at + 1] == '"':
                at = yield from _interpolated(text, at)
        elif number := _NUMBER.match(text, at):
            yield number.group(), at
            at = number.end()
        else:
            if nested and text[at] == "{":
                braces += 1
            elif nested and text[at] == "}":
                if not braces:
                    return at + 1
                braces -= 1
            if not text[at].isspace():
                yield text[at], at
            at += 1
    return len(text)


def live_tokens(text: str) -> Iterator[tuple[str, int]]:
    """Each word, number and other character of `text` outside comments and string literals,
    with its offset. A name in guillemets is one token."""
    yield from _walk(text, 0)


def has_live_sorry(text: str) -> bool:
    return any(token == "sorry" for token, _ in live_tokens(text))

"""The live tokens of Lean source, with comments and string literals left out."""

import re
from collections.abc import Iterator

_WORD = re.compile(r"[^\W\d][\w'!?]*")
_NUMBER = re.compile(r"0[xXbBoO][0-9a-fA-F_]+|[0-9][0-9_]*(?:\.[0-9_]+)?(?:[eE][+-]?[0-9]+)?")
_RAW = re.compile(r'r(#*)"')
_CHAR = re.compile(r"'(?:\\.|[^\\'\n])'")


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


def live_tokens(text: str) -> Iterator[str]:
    """Each word, number and other character of `text` outside comments and string literals."""
    depth = 0
    at = 0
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
            at += 2
        elif text[at] == '"':
            at = _skip_string(text, at)
        elif raw := _RAW.match(text, at):
            at = _skip_raw(text, raw.end(), raw.group(1))
        elif found := _CHAR.match(text, at):
            at = found.end()
        elif word := _WORD.match(text, at):
            yield word.group()
            at = word.end()
        elif number := _NUMBER.match(text, at):
            yield number.group()
            at = number.end()
        else:
            if not text[at].isspace():
                yield text[at]
            at += 1


def has_live_sorry(text: str) -> bool:
    return any(token == "sorry" for token in live_tokens(text))

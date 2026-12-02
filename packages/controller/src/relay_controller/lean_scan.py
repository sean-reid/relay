"""Whether Lean source holds a live `sorry`: not inside a comment or a string literal."""

import re

_WORD = re.compile(r"[^\W\d][\w'!?]*")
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


def has_live_sorry(text: str) -> bool:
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
        elif found := _CHAR.match(text, at):
            at = found.end()
        elif word := _WORD.match(text, at):
            if word.group() == "sorry":
                return True
            at = word.end()
        else:
            at += 1
    return False

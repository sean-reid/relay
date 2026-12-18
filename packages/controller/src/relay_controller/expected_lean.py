"""The tests a Lean test file declares with `test "name" := body` or `test "name" in M := body`,
read from its source without running Lean."""

import re

IDENTIFIER = re.compile(r"[A-Za-z0-9_'!?.\u00a1-\U0010ffff]")
ESCAPES = {"\\": "\\", '"': '"', "'": "'", "n": "\n", "t": "\t", "r": "\r"}
HEX = "0123456789abcdefABCDEF"
AFTER_NAME = re.compile(r"\s*(?::=|in\s)")


def _string(source: str, at: int) -> tuple[str | None, int]:
    """The value of the string literal whose opening quote is at `at` and the index after it;
    the value is None when an escape is not one Lean reads."""
    out: list[str] = []
    ok = True
    at += 1
    while at < len(source):
        char = source[at]
        if char == '"':
            return ("".join(out) if ok else None), at + 1
        if char != "\\":
            out.append(char)
            at += 1
            continue
        code = source[at + 1 : at + 2]
        if code in ESCAPES:
            out.append(ESCAPES[code])
            at += 2
        elif code in ("x", "u"):
            size = 2 if code == "x" else 4
            digits = source[at + 2 : at + 2 + size]
            if len(digits) == size and all(c in HEX for c in digits):
                out.append(chr(int(digits, 16)))
            else:
                ok = False
            at += 2 + size
        elif code == "\n":
            at += 2
            while at < len(source) and source[at] in " \t\r\n":
                at += 1
        else:
            ok = False
            at += 2
    return None, at


def _block_end(source: str, at: int) -> int:
    """The index after the `/- ... -/` comment that starts at `at`; comments nest."""
    depth = 0
    while at < len(source):
        if source.startswith("/-", at):
            depth += 1
            at += 2
        elif source.startswith("-/", at):
            depth -= 1
            at += 2
            if depth == 0:
                return at
        else:
            at += 1
    return at


def _char_end(source: str, at: int) -> int:
    """The index after the character literal that starts at `at`, or after the quote when it is
    not one."""
    if source[at + 1 : at + 2] == "\\":
        end = source.find("'", at + 3)
        return at + 1 if end < 0 else end + 1
    return at + 3 if source[at + 2 : at + 3] == "'" else at + 1


def _skip_string(source: str, at: int) -> int:
    """The index after the string literal whose quote is at `at`; one that follows `!` is
    interpolated, and the code in its braces may hold strings of its own."""
    interpolated = source[at - 1 : at] == "!"
    at += 1
    while at < len(source):
        char = source[at]
        if char == "\\":
            at += 2
        elif char == '"':
            return at + 1
        elif char == "{" and interpolated:
            at = _skip_code(source, at + 1)
        else:
            at += 1
    return at


def _skip_code(source: str, at: int) -> int:
    """The index after the `}` that closes the brace opened before `at`."""
    depth = 1
    while at < len(source):
        char = source[at]
        if char == '"':
            at = _skip_string(source, at)
            continue
        if char == "'" and not (at and IDENTIFIER.match(source[at - 1])):
            at = _char_end(source, at)
            continue
        depth += (char == "{") - (char == "}")
        at += 1
        if depth == 0:
            break
    return at


def names_in(source: str) -> list[str]:
    """The names of the tests `source` declares, as `relay-lean-test` records them: in order,
    comments and string literals skipped, a newline in a name read as a space."""
    names: list[str] = []
    at = 0
    while at < len(source):
        if source.startswith("--", at):
            end = source.find("\n", at)
            at = len(source) if end < 0 else end
        elif source.startswith("/-", at):
            at = _block_end(source, at)
        elif source[at] == '"':
            at = _skip_string(source, at)
        elif source[at] == "'" and not (at and IDENTIFIER.match(source[at - 1])):
            at = _char_end(source, at)
        elif source.startswith("test", at) and (at == 0 or not IDENTIFIER.match(source[at - 1])):
            at += 4
            after = re.compile(r"\s+(?=\")").match(source, at)
            if after is None:
                continue
            value, end = _string(source, after.end())
            if value is not None and AFTER_NAME.match(source, end):
                names.append(value.replace("\n", " "))
            at = end
        else:
            at += 1
    return names

"""The arguments a statement is evaluated on, held to a small allowlist of plain data.

The text becomes part of a Lean file that is compiled and run, so it may hold only decimal
integers, backslash-free string and char literals, true and false, lists, arrays, tuples, type
ascriptions, and the names in ALLOWED. Every other character or name is refused, so no raw string,
comment, binder, command or function can appear. Brackets must balance and never close more than
they opened. Names that can run code are also refused by a denylist, as a second layer.
"""

import re

INTEGER = re.compile(r"-?[0-9]+")
STRING = re.compile(r'"[^"\\]*"')
CHAR = re.compile(r"'[^'\\]'")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
ALLOWED = frozenset(
    [
        "Nat",
        "Int",
        "String",
        "Char",
        "Bool",
        "List",
        "Array",
        "Option",
        "Prod",
        "Fin",
        "Option.some",
        "Option.none",
        "some",
        "none",
        "Nat.succ",
        "Nat.zero",
        "List.nil",
        "List.cons",
        "true",
        "false",
    ]
)
OPENERS = {"(": ")", "[": "]", "⟨": "⟩"}
CLOSERS = frozenset(OPENERS.values())
PUNCTUATION = frozenset(",:")
BANNED_PREFIXES = ("dbg", "unsafe", "IO", "panic", "trace", "run", "System", "Lean")
BANNED_PARTS = ("Process", "FS")
WORD_CHARS = re.compile(r"[A-Za-z0-9_'!#]")


def _name_problem(name: str) -> str | None:
    if name not in ALLOWED:
        return f"the name {name} is not one of the names arguments may use"
    for part in name.split("."):
        if part.startswith(BANNED_PREFIXES) or any(word in part for word in BANNED_PARTS):
            return f"the name {part} can run code"
    return None


def args_problem(text: str) -> str | None:
    """Why `text` is not plain data for a theorem's arguments, or None when it is."""
    if text != text.strip() or not text.isprintable():
        return "arguments are one line of printable text with no outer spaces"
    stack: list[str] = []
    at = 0
    while at < len(text):
        char = text[at]
        if char == " ":
            at += 1
        elif char in OPENERS:
            stack.append(OPENERS[char])
            at += 1
        elif text.startswith("#[", at):
            stack.append("]")
            at += 2
        elif char in CLOSERS:
            if not stack or stack.pop() != char:
                return f"{char} closes nothing that the arguments opened"
            at += 1
        elif char in PUNCTUATION:
            at += 1
        else:
            literal = next(
                (m for p in (STRING, CHAR, INTEGER) if (m := p.match(text, at)) is not None), None
            )
            if literal is not None:
                if at and WORD_CHARS.match(text[at - 1]):
                    return "a literal cannot touch the text before it"
                at = literal.end()
            elif (named := NAME.match(text, at)) is not None:
                if problem := _name_problem(named.group()):
                    return problem
                at = named.end()
            else:
                return f"{char!r} is not allowed in arguments"
    return f"a bracket is left open: {''.join(reversed(stack))}" if stack else None

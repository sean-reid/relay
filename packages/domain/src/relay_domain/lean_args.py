"""The arguments a statement is evaluated on, held to plain data.

The text becomes part of a Lean file that is compiled and run, so it may hold literals, lists,
tuples, type ascriptions and dotted names, and nothing that can bind, print, or reach the
machine: no comment, tactic block, function, `do`, `#` command, or name from the families that
run code. Brackets must balance and never close more than they opened, string literals aside.
"""

import re

NUMBER = re.compile(r"-?(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)")
STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
CHAR = re.compile(r"'(?:[^'\\]|\\[nrt\\'\"]|\\x[0-9a-fA-F]{2})'")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
OPENERS = {"(": ")", "[": "]", "⟨": "⟩"}
CLOSERS = frozenset(OPENERS.values())
PUNCTUATION = frozenset(",:")
KEYWORDS = frozenset(
    [
        "by",
        "do",
        "fun",
        "let",
        "have",
        "show",
        "from",
        "match",
        "with",
        "if",
        "then",
        "else",
        "open",
        "in",
        "where",
        "at",
        "end",
        "namespace",
        "section",
        "variable",
        "theorem",
        "lemma",
        "def",
        "instance",
        "example",
        "macro",
        "syntax",
        "elab",
        "unsafe",
        "partial",
        "mutual",
        "calc",
        "deriving",
        "class",
        "structure",
        "inductive",
        "abbrev",
        "universe",
        "set_option",
        "attribute",
        "import",
        "termination_by",
        "decreasing_by",
        "return",
        "for",
        "while",
        "try",
        "catch",
        "finally",
        "mut",
    ]
)
BANNED_PREFIXES = ("dbg", "unsafe", "IO", "panic", "trace", "run", "System", "Lean")
BANNED_PARTS = ("Process", "FS")
BANNED_WORDS = frozenset({"EIO", "BaseIO", "ST", "EST", "Task", "IO"})


def _name_problem(name: str) -> str | None:
    for part in name.split("."):
        if part in KEYWORDS:
            return f"the keyword {part} is not data"
        if part in BANNED_WORDS or part.startswith(BANNED_PREFIXES):
            return f"the name {part} can run code"
        if any(word in part for word in BANNED_PARTS):
            return f"the name {part} can reach the machine"
    return None


def args_problem(text: str) -> str | None:
    """Why `text` is not plain data for a theorem's arguments, or None when it is."""
    if text != text.strip() or not text.isprintable():
        return "arguments are one line of printable text with no outer spaces"
    stack: list[str] = []
    at = 0
    while at < len(text):
        char = text[at]
        if char in " \t":
            at += 1
            continue
        if char in OPENERS:
            stack.append(OPENERS[char])
            at += 1
            continue
        if char == "#" and text.startswith("#[", at):
            stack.append("]")
            at += 2
            continue
        if char in CLOSERS:
            if not stack or stack.pop() != char:
                return f"{char} closes nothing that the arguments opened"
            at += 1
            continue
        if char in PUNCTUATION:
            at += 1
            continue
        for pattern in (STRING, CHAR, NUMBER, NAME):
            found = pattern.match(text, at)
            if found is not None:
                break
        else:
            return (
                f"{char!r} is not allowed in arguments, which are literals, lists, tuples and names"
            )
        if pattern is NAME and (problem := _name_problem(found.group())):
            return problem
        at = found.end()
    return f"a bracket is left open: {''.join(reversed(stack))}" if stack else None

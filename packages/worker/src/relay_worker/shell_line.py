"""A shell line cut into the words a description may read. Quoted text, substitutions, escapes
and comments are skipped, and the word that held one is marked so that it is never shown."""

import re
from dataclasses import dataclass, field

_REDIRECT = re.compile(r"<<<|<<-|<<|>>|>&|<&|&>>|&>|>\||<>|[<>]")
_JOIN = re.compile(r"\|\||&&|\|&|;;|[|;&\n]")
_JOINS = {"||": "||", "&&": "&&", "|": "|", "|&": "|"}


@dataclass(frozen=True)
class Word:
    text: str
    # False when part of the word was skipped.
    whole: bool


@dataclass
class Segment:
    """One command of the line and the operator that joins it to the one before."""

    joined: str = ""
    words: list[Word] = field(default_factory=list)
    # Each redirect and the word after it.
    redirects: list[tuple[str, Word]] = field(default_factory=list)
    skipped: bool = False


def _closing(text: str, at: int, closer: str) -> int | None:
    """The index after the `closer` that ends what was opened before `at`, or None."""
    stack = [closer]
    while at < len(text):
        char, top = text[at], stack[-1]
        if top == "'":
            if char == "'":
                stack.pop()
        elif char == "\\":
            at += 1
        elif top == "$'":
            if char == "'":
                stack.pop()
        elif char == top:
            stack.pop()
        elif text.startswith("$(", at):
            stack.append(")")
            at += 1
        elif char == "`":
            stack.append("`")
        elif top != '"' and char in "\"'(":
            stack.append(")" if char == "(" else char)
        at += 1
        if not stack:
            return at
    return None


def _opening(text: str, at: int) -> tuple[int, str] | None:
    """The length and closer of the quote or substitution that starts at `at`."""
    for opener, closer in (("$(", ")"), ("$'", "$'"), ("<(", ")"), (">(", ")")):
        if text.startswith(opener, at):
            return len(opener), closer
    return (1, text[at]) if text[at] in "\"'`" else None


def segments(line: str) -> list[Segment]:
    """The commands of `line`, in order. A quote left open ends the reading, and so does the
    end of a line that started a heredoc."""
    found = [Segment()]
    word, whole, redirect, heredoc = "", True, "", False

    def end() -> None:
        nonlocal word, whole, redirect
        if not word and whole:
            return
        if redirect:
            found[-1].redirects.append((redirect, Word(word, whole)))
        else:
            found[-1].words.append(Word(word, whole))
        word, whole, redirect = "", True, ""

    at = 0
    while at < len(line):
        char = line[at]
        if (opened := _opening(line, at)) is not None:
            length, closer = opened
            whole = False
            found[-1].skipped = True
            closed = _closing(line, at + length, closer)
            if closed is None:
                break
            at = closed
        elif char == "\\":
            if not line.startswith("\\\n", at):
                whole = False
                found[-1].skipped = True
            at += 2
        elif char == "#" and not word and whole:
            found[-1].skipped = True
            newline = line.find("\n", at)
            at = len(line) if newline < 0 else newline
        elif operator := _REDIRECT.match(line, at):
            end()
            redirect = operator[0]
            heredoc = heredoc or redirect in ("<<", "<<-")
            at = operator.end()
        elif operator := _JOIN.match(line, at):
            end()
            if heredoc and operator[0] == "\n":
                found[-1].skipped = True
                break
            found.append(Segment(_JOINS.get(operator[0], ";")))
            redirect = ""
            at = operator.end()
        elif char in "()":
            # `case` patterns and subshells: the word beside one is not read.
            whole = whole and not word
            found[-1].skipped = True
            end()
            at += 1
        elif char.isspace():
            end()
            at += 1
        else:
            word += char
            at += 1
    end()
    return [segment for segment in found if segment.words or segment.redirects or segment.skipped]

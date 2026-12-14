"""The negation of a trusted Lean statement, as a theorem a worker can be asked to prove.

`theorem t (x : a) (h : P x) : Q x` is negated as `theorem t_negation : ¬ ∀ (x : a) (h : P x),
Q x`, so every binder, implicit and instance-implicit ones too, is quantified inside the
negation. The text is built from the signature, and Lean then decides whether it is the negation:
the elaboration text compiles the original beside it and asks for `rfl` between the original's
type and the quantified form, so a statement that depends on a `variable`, or one this parse got
wrong, fails there and is never offered as a negation.
"""

import re
import secrets
from dataclasses import dataclass

from relay_controller.lean_scan import live_tokens
from relay_controller.vet_lean import declaration

OPENING = "([{⦃⟨"
CLOSING = ")]}⦄⟩"
SUFFIX = "_negation"
KEYWORD = re.compile(r"\b(?:theorem|lemma)\b")


class NegationError(Exception):
    """The statement could not be negated; the message says why, in a line."""


@dataclass(frozen=True)
class Negation:
    """`theorem` is the full name of the negated theorem, `statement` the trusted file with the
    theorem replaced by it, and `elaboration` a file that compiles without an error only when
    the negated theorem is the negation of the original."""

    theorem: str
    statement: str
    elaboration: str


def _flat(text: str) -> str:
    return " ".join(text.split())


def _bounds(text: str, start: int) -> tuple[int, int]:
    """The offsets of the first colon outside brackets after `start`, and of the `:=` after it."""
    depth = 0
    colon = -1
    previous = ("", -2)
    for token, found in live_tokens(text[start:]):
        at = found + start
        if token in OPENING:
            depth += 1
        elif token in CLOSING:
            depth -= 1
        elif token == "=" and previous == (":", at - 1) and depth == 0:
            if colon < 0:
                raise NegationError("the theorem has no statement after its binders")
            return colon, at - 1
        elif token == ":" and depth == 0 and colon < 0:
            colon = at
        previous = (token, at)
    raise NegationError("the theorem has no `:=` after its statement")


def _own_doc(text: str, end: int) -> int:
    """Where the doc comment that ends at `end`, just before the theorem, begins; `end` when the
    theorem has none. A plain or module comment between the two means it has none."""
    spans: list[tuple[int, int]] = []
    at, depth, begin = 0, 0, 0
    while at < end:
        pair = text[at : at + 2]
        if depth:
            if pair == "/-":
                depth += 1
                at += 2
            elif pair == "-/":
                depth -= 1
                at += 2
                if not depth:
                    spans.append((begin, at))
            else:
                at += 1
        elif pair == "--":
            line = text.find("\n", at)
            at = end if line < 0 else line
        elif pair == "/-":
            begin, depth = at, 1
            at += 2
        elif text[at] == '"':
            at += 1
            while at < end and text[at] != '"':
                at += 2 if text[at] == "\\" else 1
            at += 1
        else:
            at += 1
    if spans and text[spans[-1][1] : end].strip() == "" and text.startswith("/--", spans[-1][0]):
        return spans[-1][0]
    return end


def negate(text: str, theorem: str) -> Negation:
    """The negation of `theorem` in the trusted file `text`. The file before the theorem is kept
    byte for byte, in the statement and in the elaboration alike."""
    found = declaration(theorem).search(text)
    if found is None:
        last = re.escape(theorem.rsplit(".", 1)[-1])
        if re.search(rf"\b(?:theorem|lemma)\s+(?:[\w.«»']*\.)?{last}\.\{{", text):
            raise NegationError("the theorem names its universes, which is not supported")
        raise NegationError(f"theorem {theorem} is not declared in the file")
    keyword = KEYWORD.search(found.group())
    assert keyword is not None
    prefix = found.group()[: keyword.start()]
    name = found.group()[keyword.end() :].strip()
    colon, end = _bounds(text, found.end())
    header = text[found.start() : end]
    if "--" in header or "/-" in header:
        raise NegationError("the signature holds a comment")
    binders, conclusion = _flat(text[found.end() : colon]), _flat(text[colon + 1 : end])
    if not conclusion:
        raise NegationError("the theorem has no statement after its binders")
    quantified = f"∀ {binders}, {conclusion}" if binders else f"({conclusion})"
    negated = f"{name}{SUFFIX}"
    lead = text[: _own_doc(text, found.start())]
    if any(True for _ in live_tokens(lead)) and [t for t, _ in live_tokens(lead)][-1] == "in":
        raise NegationError("a command modifier ending in `in` applies to the theorem alone")
    declared = f"/-- The negation of `{name}`. -/\n{prefix}theorem {negated} : ¬ {quantified}"
    nonce = secrets.token_hex(4)
    elaboration = (
        f"{lead}{header.rstrip()} := by sorry\n\n"
        f"{declared} := by sorry\n\n"
        f"example := (rfl : (type_of% @{theorem}) = ({quantified}))\n\n"
        f"theorem relay_discard_{nonce} : True {text[end:]}"
    )
    return Negation(f"{theorem}{SUFFIX}", f"{lead}{declared} {text[end:]}", elaboration)

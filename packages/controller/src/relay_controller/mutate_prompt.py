"""What the model that proposes mutations is asked, and the boundary it answers across."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

MAX_SOURCE_CHARS = 60000
SYSTEM = (
    "You help find rules that a set of tests does not enforce. You are given a specification "
    "and a correct solution to it. Propose single edits to the solution, each of which breaks "
    "exactly one rule the specification states and leaves the code plausible. Hidden tests "
    "exist and you cannot see them; do not try to guess them."
)


class ProposalError(Exception):
    """The model could not be asked, or its answer could not be read."""


class SpendCapError(ProposalError):
    """The call could not be made within the spend cap."""


@dataclass(frozen=True)
class Reply:
    """What the model said and what the call cost."""

    text: str
    spent: Decimal


class Proposer(Protocol):
    def __call__(self, system: str, prompt: str, *, limit_usd: Decimal, seconds: float) -> Reply:
        """Ask the model once. Raises SpendCapError when the call cannot fit `limit_usd` and
        ProposalError when it fails or runs past `seconds`."""
        ...


def _shown(title: str, files: Mapping[str, str]) -> str:
    return "\n\n".join(f"{title} {path}:\n```\n{text}\n```" for path, text in files.items())


def prompt(
    brief: str,
    context: Mapping[str, str],
    solution: Mapping[str, str],
    hidden: int,
    limit: int,
) -> str:
    """The request for one task: its brief, context files and the reference's files for it. Of the
    checks it says only how many are held out."""
    held = (
        f"{hidden} further checks are held out and cannot be shown."
        if hidden
        else "No check is held out."
    )
    return (
        f"The brief:\n{brief[:MAX_SOURCE_CHARS]}\n\n"
        + (_shown("Context file", context) + "\n\n" if context else "")
        + _shown("Solution file", solution)
        + "\n\n"
        + f"{held} Propose at most {limit} edits. Answer with a JSON list and nothing else. Each "
        'item is an object {"file": ..., "old": ..., "new": ..., "rule": ...}. `file` is one '
        "of the solution files above. `old` is text that occurs exactly once in that file and "
        "`new` replaces it. `rule` is the sentence of the brief or a context file that the "
        "edit breaks: one exact sentence copied character for character from the source, as one "
        "unbroken passage, not reworded, joined or shortened. Make each edit small, keep the code compiling "
        "where you can, and break one rule at a time. Do not edit tests."
    )


def template_digest() -> str:
    """A hash of the words the model is given besides the task's own files."""
    text = SYSTEM + prompt("", {}, {}, 0, 0)
    return hashlib.sha256(text.encode()).hexdigest()

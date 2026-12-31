"""The plain words the owner reads in place of relay's internal terms.

`dashboard/src/runs/words.ts` holds the same list, and a test keeps the two equal.
"""

import re
from collections.abc import Mapping
from types import MappingProxyType

VOCABULARY: Mapping[str, str] = MappingProxyType(
    {
        "gross ceiling": "budget",
        "ceiling": "budget",
        "escalation pool": "money set aside for stronger models",
        "escalated": "moved to a stronger model",
        "escalation": "move to a stronger model",
        "committed": "used or reserved",
        "held by running work": "reserved for work in progress",
        "candidate": "combined change",
        "head": "latest commit",
        "integrated": "added",
        "breaker": "tried to break it",
        "probe": "try",
        "probes": "tries",
        "route policy": "model",
        "tier": "model",
        "carried": "reused",
        "carry record": "notes on what was reused",
        "reopened": "run again",
        "evidence": "record of what was done",
        "controller": "relay",
        "loop": "relay",
        "manifest": "handoff",
        "pending": "waiting",
        "rejected": "did not pass",
        "fenced": "set aside",
        "timed_out": "ran out of time",
        "not_run": "not run",
        "inconclusive": "unclear",
        "environment_error": "could not run",
    }
)

# A term inside a longer name, a path or a file name is not the term.
_TERM = re.compile(
    r"(?<![\w/.-])("
    + "|".join(re.escape(term) for term in sorted(VOCABULARY, key=len, reverse=True))
    + r")s?(?![\w/-]|\.\w)",
    re.IGNORECASE,
)


def internal_terms(text: str) -> list[str]:
    """The internal terms `text` uses as whole words."""
    return [found.group(1).lower() for found in _TERM.finditer(text)]


def outcome_words(outcome: str) -> str:
    """A check's outcome as the run page says it."""
    return VOCABULARY.get(outcome, outcome.replace("_", " "))

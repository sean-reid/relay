"""Telling a worker crash that an outage causes from one the same request repeats.

An outage ends when the thing that was away comes back, so a run waits it out for as long as it
lasts. A crash that is not one ends the same way every time, so the attempts that ended in it
are counted from the stored records, which hold the attempt's state and its detail.
"""

import re

from relay_controller.scripted import OutageError
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord
from relay_store.errors import StoreUnavailableError

OUTAGES = (OutageError, OSError, StoreUnavailableError)
CRASHED = "the worker crashed: "
CUT_OFF = "the worker was cut off by an outage: "
QUOTE_CHARS = 300
_AMOUNT = re.compile(r"\$\d[\d.,]*")
_CLASS_NAME = re.compile(r"\b[A-Z]\w*(?:Error|Exception):\s*")


def is_outage(error: Exception) -> bool:
    """Whether the worker's exception means something it depends on was away or too slow: the
    provider answering 429 or 5xx or not at all, a lost connection, a timeout, an unavailable
    store, or the machine's own I/O failing (an OSError, which includes the first two)."""
    return isinstance(error, OUTAGES)


def crash_detail(error: Exception) -> str:
    """The detail the attempt keeps. Its start tells a later reader which kind it was."""
    return f"{CUT_OFF if is_outage(error) else CRASHED}{error}"


def _opaque(word: str) -> bool:
    """Whether the word looks like an id, an amount of time or a count too long to repeat."""
    digits = sum(c.isdigit() for c in word)
    letters = sum(c.isalpha() for c in word)
    return len(word) >= 8 and digits > 0 and (letters > 0 or digits >= 6)


def stable(detail: str) -> str:
    """The detail without what changes between two crashes of the same cause: request ids,
    container ids, temporary paths, timestamps and amounts of money. Small numbers stay, since a
    status of 1 and a status of 137 are different failures."""
    words = _AMOUNT.sub("$_", detail).split()
    return " ".join("_" if _opaque(word) else word for word in words)


def crash_key(attempt: AttemptRecord) -> tuple[int, str] | None:
    """What identifies the failure of an attempt the worker's crash ended, or None for any other
    attempt, a crash an outage caused, and one the controller's own stop left."""
    if (
        attempt.state is AttemptState.CRASHED
        and attempt.failure_category is FailureCategory.INFRASTRUCTURE
        and attempt.detail.startswith(CRASHED)
    ):
        return attempt.rung, stable(attempt.detail)
    return None


def quoted(detail: str) -> str:
    """The failure as the owner reads it: without the controller's prefix or an exception name."""
    text = _CLASS_NAME.sub("", detail.removeprefix(CRASHED)).strip()
    return text if len(text) <= QUOTE_CHARS else f"{text[:QUOTE_CHARS]}..."

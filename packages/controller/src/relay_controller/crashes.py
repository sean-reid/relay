"""Telling a worker crash that an outage causes from one the same request repeats.

An outage ends when the thing that was away comes back, so a run waits it out for as long as it
lasts. A crash that is not one ends the same way every time, so the attempts that ended in it
are counted from the stored records, which hold the attempt's state and its detail.
"""

import errno
import re
import socket
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

from relay_controller.container import SetupError, SetupOutageError
from relay_controller.deps_types import DependencyOutageError
from relay_controller.dockerio import Daemon, SandboxError, probe_daemon
from relay_controller.sandbox_memory import MemoryUnreadableError
from relay_controller.scripted import LimitLoweredError, OutageError, ProviderRefusedError
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord
from relay_store.errors import StoreUnavailableError

OUTAGES = (
    OutageError,
    SetupOutageError,
    MemoryUnreadableError,
    ConnectionError,
    TimeoutError,
    StoreUnavailableError,
)
UNREACHABLE = frozenset({errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.EHOSTDOWN})
CLEARS_BY_ITSELF = frozenset(
    {errno.ENOSPC, errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN} | UNREACHABLE
)
CRASHED = "the worker crashed: "
REFUSED = "the provider refused the worker's key: "
CUT_OFF = "the worker was cut off by an outage: "
LIMITED = "the machine's memory ended the attempt: "
DISK_FULL_CHECKS = "the checks could not run because the disk is full"
QUOTE_CHARS = 300
NO_SPACE = re.compile(r"no space left on device", re.IGNORECASE)
UNITS = r"seconds?|secs?|ms|milliseconds?|minutes?|hours?|bytes|[KMG]i?B|tokens?"
_AMOUNT = re.compile(r"\$\d[\d.,]*")
_NUMBER = re.compile(rf"(?<![\w.$])(\d+(?:[.,]\d+)*)(?:(%|[A-Za-z]+)|\s(?:{UNITS})\b)?")
_STAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_CLOCK = re.compile(r"(?<![\w:.])\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?![\w:])")
_CLASS_NAME = re.compile(r"\b[A-Z]\w*(?:Error|Exception):\s*")


def is_network_outage(error: Exception) -> bool:
    """Whether the exception is the network being away: a name that does not resolve, an
    unreachable network or host, a lost connection, or a timeout."""
    if isinstance(error, ConnectionError | TimeoutError | socket.gaierror):
        return True
    return isinstance(error, OSError) and error.errno in UNREACHABLE


def is_outage(error: Exception) -> bool:
    """Whether the worker's exception means something it depends on was away or too slow: the
    provider, the network, the Docker daemon, an unavailable store, a setup that ran out of time,
    memory or space, or the machine out of disk, memory or descriptors, which an operator or time
    fixes. A SandboxError is one only when the daemon is clearly down, whether a probe found it
    so when the error was raised or finds it so now; a daemon that answers or is only slow leaves
    it the request's own, since a candidate can cause one. So is a setup that ran and exited.
    Any other OSError, a missing file or a refused permission, is the request's own."""
    if isinstance(error, OUTAGES) or is_network_outage(error):
        return True
    if isinstance(error, SandboxError) and not isinstance(error, SetupError):
        return (error.daemon or probe_daemon()) is Daemon.DOWN
    return isinstance(error, OSError) and error.errno in CLEARS_BY_ITSELF


class DiskFullError(Exception):
    """A step ended because the disk is full, after the task was set aside with nothing counted."""


def is_disk_full(error: BaseException | None, host_low: Callable[[], bool] = lambda: True) -> bool:
    """Whether the exception, or the one that caused it, says this machine's disk is out of space
    or quota: the errno of a write, which is this machine's, or the text of a Docker build, a
    container or an install, which counts only while `host_low` says a volume is low. A sandbox
    that fills its own space, or a setup that prints the words, is not the machine's disk."""
    while error is not None:
        if isinstance(error, DiskFullError):
            return True
        if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            return True
        if (
            isinstance(error, OSError | SandboxError | DependencyOutageError)
            and not isinstance(error, SetupError)
            and NO_SPACE.search(str(error))
            and host_low()
        ):
            return True
        error = error.__cause__
    return False


def disk_full_checks(checks: Iterable[CheckRecord], host_low: Callable[[], bool]) -> bool:
    """Whether a check that could not run says the disk is full while a volume is low."""
    return (
        any(
            c.outcome is CheckOutcome.ENVIRONMENT_ERROR and NO_SPACE.search(c.detail)
            for c in checks
        )
        and host_low()
    )


def crash_detail(error: Exception) -> str:
    """The detail the attempt keeps. Its start tells a later reader which kind it was."""
    if isinstance(error, ProviderRefusedError):
        return f"{REFUSED}{error}"
    if isinstance(error, LimitLoweredError):
        return f"{LIMITED}{error}"
    return f"{CUT_OFF if is_outage(error) else CRASHED}{error}"


def _opaque(word: str) -> bool:
    """Whether the word looks like an id: long, with a digit and a letter, or many digits."""
    digits = sum(c.isdigit() for c in word)
    letters = sum(c.isalpha() for c in word)
    return len(word) >= 8 and digits > 0 and (letters > 0 or digits >= 6)


def _number(found: re.Match[str]) -> str:
    number = found.group(1)
    long = sum(c.isdigit() for c in number) >= 4 or "." in number or "," in number
    return "_" if long or found.group(0) != number else number


def stable(detail: str) -> str:
    """The detail without what changes between two crashes of the same cause: ids, paths of
    temporary directories, dates and clock times, amounts, durations, sizes and counts. A number
    of one to three digits stays, since a status of 1 and a status of 137 are different
    failures."""
    text = _CLOCK.sub("_", _STAMP.sub("_", detail))
    text = _NUMBER.sub(_number, _AMOUNT.sub("$_", text))
    return " ".join("_" if _opaque(word) else word for word in text.split())


def crashed_on_its_own(attempt: AttemptRecord) -> bool:
    """Whether the worker's crash ended the attempt, and no outage explains it. A refusal of the
    key counts as one, since the provider's model list does not show it ending."""
    return (
        attempt.state is AttemptState.CRASHED
        and attempt.failure_category is FailureCategory.INFRASTRUCTURE
        and attempt.detail.startswith((CRASHED, REFUSED))
    )


def passed_over(attempt: AttemptRecord) -> bool:
    """An attempt that says nothing about whether the request crashes: one a hold or the owner
    cancelled, and one an outage ended."""
    return attempt.state is AttemptState.CANCELLED or (
        attempt.state is AttemptState.CRASHED and attempt.detail.startswith(CUT_OFF)
    )


def crash_key(attempt: AttemptRecord) -> tuple[int, str] | None:
    """The rung and the stable detail of an attempt the worker's own crash ended, else None."""
    return (attempt.rung, stable(attempt.detail)) if crashed_on_its_own(attempt) else None


def crash_rung(attempt: AttemptRecord) -> int | None:
    """The rung of an attempt the worker's own crash ended, whatever its text, else None."""
    return attempt.rung if crashed_on_its_own(attempt) else None


def _scrubbed(text: str) -> str:
    """The text with the home and temporary directories of this machine replaced."""
    places = {
        str(Path.home()): "<home>",
        tempfile.gettempdir(): "<tmp>",
        str(Path(tempfile.gettempdir()).resolve()): "<tmp>",
    }
    for place, name in sorted(places.items(), key=lambda item: -len(item[0])):
        if place not in ("", "/"):
            text = text.replace(place, name)
    return text


def quoted(detail: str) -> str:
    """The failure as the report shows it: without the controller's prefix or an exception name,
    with this machine's home and temporary paths replaced, and cut short."""
    prefix = CRASHED if detail.startswith(CRASHED) else REFUSED
    text = _CLASS_NAME.sub("", _scrubbed(detail.removeprefix(prefix))).strip()
    return text if len(text) <= QUOTE_CHARS else f"{text[:QUOTE_CHARS]}..."

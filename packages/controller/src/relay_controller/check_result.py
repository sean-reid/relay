"""What a runner reports about one check, and the lines that name its faults."""

from enum import StrEnum
from typing import NamedTuple

from relay_domain.acceptance import CheckOutcome


class Fault(StrEnum):
    """Why a check gave no pass or fail of its own."""

    TIMED_OUT = "timed_out"
    SIGNALLED = "signalled"
    UNSTARTABLE = "unstartable"


class Executed(NamedTuple):
    """The outcome, the exit status, a detail, the fault when one applies, and the signal number."""

    outcome: CheckOutcome
    status: int | None
    detail: str
    fault: Fault | None = None
    signal: int | None = None


def limit_line(seconds: float) -> str:
    return f"timed out after {seconds:g} second{'' if seconds == 1 else 's'}"


def timed_out_line(check_id: str, seconds: float) -> str:
    return f"{check_id} {limit_line(seconds)}"


def signalled_line(check_id: str, number: int) -> str:
    return f"{check_id} was stopped by signal {number}"


def unstartable_line(check_id: str) -> str:
    return f"{check_id} could not be started: its program is missing or not executable"

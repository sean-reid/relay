"""What a runner reports about one check, and the lines that name its faults."""

from enum import StrEnum
from typing import NamedTuple

from relay_controller.sandbox_memory import MEMORY_KILLED as MEMORY_KILLED
from relay_domain.acceptance import CheckOutcome


class Fault(StrEnum):
    """Why a check gave no pass or fail of its own."""

    TIMED_OUT = "timed_out"
    SIGNALLED = "signalled"
    UNSTARTABLE = "unstartable"
    SANDBOX = "sandbox"
    SETUP = "setup"
    HANDOFF = "handoff"


class Executed(NamedTuple):
    """The outcome, the exit status, a detail, the fault when one applies, the signal number,
    the limit a timeout ran under when it is not the check's own, and the digest of the inputs
    a Lean verification read, when the controller could account for all of them, and whether the
    result is an earlier attempt's pass taken in place of a run."""

    outcome: CheckOutcome
    status: int | None
    detail: str
    fault: Fault | None = None
    signal: int | None = None
    seconds: float | None = None
    digest: str | None = None
    reused: bool = False


def limit_line(seconds: float) -> str:
    return f"timed out after {seconds:g} second{'' if seconds == 1 else 's'}"


def timed_out_line(check_id: str, seconds: float) -> str:
    return f"{check_id} {limit_line(seconds)}"


def signalled_line(check_id: str, number: int) -> str:
    return f"{check_id} was stopped by signal {number}"


SANDBOX_FAILED = "the sandbox failed"


def sandbox_failed_line(error: object) -> str:
    return f"{SANDBOX_FAILED}: {error}"


def held_out_sandbox_line(check_id: str) -> str:
    """The worker's line for a held-out check the sandbox failed to run: fixed, and still marked."""
    return f"held-out check {check_id} could not be run: {SANDBOX_FAILED}"


def is_sandbox_failure(detail: str) -> bool:
    """Whether a stored detail says the sandbox, and not the check, failed."""
    return detail.startswith(SANDBOX_FAILED) or detail.endswith(f": {SANDBOX_FAILED}")


HANDOFF_ERROR = "handoff error: "
HELD_OUT_HANDOFF_ERROR = " has a handoff error"


def handoff_error_line(detail: str) -> str:
    return f"{HANDOFF_ERROR}{detail}"


def held_out_handoff_line(check_id: str) -> str:
    return f"held-out check {check_id}{HELD_OUT_HANDOFF_ERROR}"


def is_handoff_error(detail: str) -> bool:
    """Whether a stored detail says the handoff, and not the candidate, is wrong."""
    return detail.startswith(HANDOFF_ERROR) or detail.endswith(HELD_OUT_HANDOFF_ERROR)


BASE_TIMED_OUT = "the command timed out on the base tree: "
BASE_KILLED = "the command was killed on the base tree: "


def base_timed_out_line(detail: str) -> str:
    return f"{BASE_TIMED_OUT}{detail}"


def base_killed_line(detail: str) -> str:
    return f"{BASE_KILLED}{detail}"


def is_base_cut_short(detail: str) -> bool:
    """Whether a stored detail says a snapshot check's run on the base tree timed out or was
    killed, which is not the candidate's doing."""
    return detail.startswith((BASE_TIMED_OUT, BASE_KILLED))


def unstartable_line(check_id: str) -> str:
    return f"{check_id} could not be started: its program is missing or not executable"


def setup_failed_line(check_id: str, detail: str) -> str:
    return f"{check_id} could not be set up: {detail}"


def held_out_setup_line(check_id: str) -> str:
    return f"held-out check {check_id} could not be set up"


SIGNALS = range(129, 160)


def blamed(
    check_id: str,
    seconds: float,
    executed: Executed,
    program: bool,
    signals: bool,
    setup: bool = False,
) -> str | None:
    """The worker's line when the candidate is at fault for how the check ended, else None.

    `seconds` is the limit the check ran under. `program` says the candidate controls the
    program that could not start, `signals` that a death by signal is the candidate's, and
    `setup` that the candidate changed what the environment's setup reads.
    """
    if executed.fault is Fault.SETUP and setup:
        return setup_failed_line(check_id, executed.detail)
    if executed.fault is Fault.TIMED_OUT:
        return timed_out_line(check_id, seconds if executed.seconds is None else executed.seconds)
    if executed.fault is Fault.SIGNALLED and signals and executed.signal is not None:
        return signalled_line(check_id, executed.signal)
    if executed.fault is Fault.UNSTARTABLE and program:
        return unstartable_line(check_id)
    return None

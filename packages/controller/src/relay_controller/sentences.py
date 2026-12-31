"""The sentences the controller writes for the owner, in the words `relay_domain.words` gives.

Every string here is one the owner reads, and a test keeps internal terms out of them. A name,
id, path or command passed in appears as it was written.
"""

from relay_domain.questions import ACCEPT_AS_IS, CANCEL_RUN, STOP

# Questions.
HELD_POINTER = (
    "The held-out tests that failed are listed on the dashboard and in `relay questions`."
)
ESCALATED_REPEAT = "The stronger model repeated the failure, so the check may be wrong."
STOPPED_CLOSED = (
    "Relay closed this question because the owner stopped the task. The owner did not answer it."
)
CANCEL_CLOSED = (
    "Relay closed this question because the owner cancelled the run. The owner did not answer it."
)
DEADLINE_CLOSED = (
    "Relay closed this question because the run passed its deadline. The owner did not answer it."
)
REVIEW_NOTE = (
    f'Choose "{ACCEPT_AS_IS}" to accept the last change, whose checks passed, or "{STOP}" '
    "to fail the task. Any other answer goes to the next attempt as a hint."
)
CUT_TAIL = (
    f'Choose "{CANCEL_RUN}" exactly to cancel the run; any other answer runs the combined '
    "check again."
)


def review_rejected(task_id: str, count: int, number: int, listed: str) -> str:
    return f"The review did not pass task {task_id} {count} times. On attempt {number} it found:\n{listed}"


def rejected_blocker(count: int) -> str:
    return f"the review did not pass it {count} times"


def checks_cut(times: str, described: str, limits: str) -> str:
    return (
        f"The combined check was cut short {times}, so the run is blocked: {described}\n"
        f"Time limit of each run of the check: {limits}."
    )


HOLD_TAIL = f'Choose "{CANCEL_RUN}" exactly to cancel the run; any other answer tries again.'


# Blockers and reasons.
POOL_SPENT = "the money set aside for stronger models is used up"
POOL_UNREADABLE = "what is left of the money set aside for stronger models could not be read"
HELD_FOR_CUT_OFF = "part of it is reserved for an attempt that was cut off"
REFUSAL_UNREAD = "the attempt's record of which budget refused could not be read"
NO_REVIEWER = "the worker cannot review a change, so its change was not accepted"
OWNER_ACCEPTED = "the owner accepted the change as it is, though the review did not pass it"
SATISFIED_EARLIER = (
    "every check passed on an attempt that changes no file: earlier work had already done this "
    "task, so its commit adds no change"
)
STOPPED_MID_ATTEMPT = "relay stopped mid-attempt"
STOPPED_OPEN = "relay stopped while this attempt was open"
STOPPED_REVIEW = "relay stopped while this review was open"
STOPPED_PLANNING = "relay stopped while planning"


def disk_full_row(holds: int) -> str:
    return f"the disk ran short {holds} times in a row while this ran"


def combined_held(why: str) -> str:
    return f"The combined check could not finish, so the run is blocked: {why}."


def warm_held(why: str) -> str:
    return (
        f"The Lean modules could not be compiled ahead of the tasks, so the run is blocked: {why}."
    )


def install_held(why: str) -> str:
    return f"The dependencies could not be installed, so the run is blocked: {why}."


def both_models(first: int, stronger: int) -> str:
    """How many of a task's attempts ran on each model."""
    return f": {first} on the first model, {stronger} on the stronger one"


def bad_change(error: object) -> str:
    return f"git could not process the change: {error}"


def conflicts(head: str) -> str:
    return f"the change conflicts with the run branch at {head}"


# The combined change.
UNJUDGED = "the combined check could not be run to a verdict, so relay will try again"


def unprocessed(error: object) -> str:
    return f"git could not process the combined change: {error}"


def unchanged(source_commit: str) -> str:
    return f"the combined change has nothing that differs from the source commit {source_commit}"


def protected(violations: str) -> str:
    return f"the combined change changed protected paths: {violations}"


def passed_all(head: str) -> str:
    return f"the combined change {head} passed every check"


def did_not_pass(described: str) -> str:
    return f"the combined change did not pass: {described}"


# Why a change was turned down before its checks ran.
def missing_commit(commit: str) -> str:
    return f"the commit {commit} of the change does not exist"


def wrong_base(commit: str, base: str) -> str:
    return f"the change {commit} does not build on its base {base}"


def reserved_path(path: str) -> str:
    return f"{path} is reserved: no change may touch it"


def discarded_path(path: str) -> str:
    return f"{path} is a path the sandbox discards, so no change may commit it"


def scan_timed_out(detail: str) -> str:
    return f"the scan timed out on this candidate ({detail})"


def not_on_path(program: str) -> str:
    return (
        f"could not start {program}: it is not on the controller's PATH. "
        "The local runner resolves check programs on the PATH the controller was started with."
    )


# Tasks of an earlier run.
BUNDLE_LOST = "its saved commit could not be restored"
REUSE_FAILED = "its reused commit cannot be used"


def tasks_disagree(faults: str) -> str:
    return f"the reused tasks do not match what is saved: {faults}"


def over_approval(
    names: str, from_run: str, why: str, approved: object, now: object, line: object
) -> str:
    return (
        f"{names} could not be reused from run {from_run} ({why}); running them lifts the "
        f"budget from ${approved} to ${now}, over the ${line} approval line"
    )


def budget_lifted(names: str, approved: object, now: object) -> str:
    return f"tasks {names} run again, so the budget is ${now}, not the ${approved} approved"


# Why a step waits for a slot.
MEMORY_IN_USE = "the machine's memory is all in use"
CPUS_IN_USE = "the machine's CPUs are all in use"
DISK_SPOKEN_FOR = "the machine's free disk is all spoken for"


# Runs the loop holds or gives up on.
BREAK_WAITING = "trying to break the result could not start yet"
DAMAGED_STORE = "the pause switch cannot be read, so relay holds every run"
DAMAGED = "the owner's request for this run cannot be read, so relay holds the run"
STEP_REASON = "this run keeps failing inside relay"
DAMAGED_REASON = "this run's saved state cannot be read, so relay leaves it alone"

_WAYS_BACK = (
    "it is tried again when the saved run changes, when you cancel it, when the machine is "
    "released to a newer version, or after a day"
)
_WAYS_BACK_KEPT = (
    "it is tried again when the saved run changes, when the machine is released to a newer "
    "version, or after a day"
)
RECORD_REASON = (
    "this run's saved state cannot be read, so relay stopped retrying it; it is tried again when "
    "that is repaired, when the machine is released to a newer version, or after a day"
)
UNREADABLE_REASON = (
    f"the handoff saved for this run cannot be read, so relay stopped retrying it; {_WAYS_BACK}"
)
KEPT_REASON = (
    "what is saved about this run's tasks cannot be read, and cancelling it needs that, so relay "
    f"stopped retrying it; {_WAYS_BACK_KEPT}"
)
CONTROL_REASON = (
    "the request you made for this run cannot be read, so relay holds the run and stopped "
    "retrying it; it is taken back when relay next runs after the request reads again, when the "
    "machine is released to a newer version, or after a day"
)
NEWER_REASON = (
    "this run's handoff names something this machine's release does not know, and the release "
    f"may be older than the handoff, so relay stopped retrying it; {_WAYS_BACK}"
)
NEWER_KEPT_REASON = (
    "what is saved for this run names something this machine's release does not know, and the "
    "release may be older than the handoff; cancelling it needs that, so relay stopped retrying "
    f"it; {_WAYS_BACK_KEPT}"
)

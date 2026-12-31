"""The publish problems the owner reads, in the words `relay_domain.words` gives."""

UNEXPECTED = "Publishing failed unexpectedly; see relay's log."
MOVED = "The run changed while it was being published."
DIVERGED = (
    "the remote branch holds commits that are not in the commit relay was about to push; "
    "nothing was pushed"
)
CLOSED_INDEX = (
    "the index pull request was closed without merging; that is the owner's call, "
    "so nothing was opened again"
)
MILESTONE_COMMIT = "the latest commit of the milestone"


def no_change(run_id: str) -> str:
    return f"run {run_id} has no combined change"


def change_not_held(commit: str) -> str:
    return f"this machine does not hold the combined change {commit}"


def source_not_held(commit: str) -> str:
    return f"this machine does not hold the source commit {commit}"


def not_held(what: str, commit: str) -> str:
    return f"this machine does not hold {what} {commit}"


def nothing_changed(run_id: str, source_commit: str) -> str:
    return f"run {run_id} changed nothing against {source_commit}; no pull request was opened"


def closed_by_owner(url: str) -> str:
    return f"{url} was closed without merging; the owner closed it, so nothing was opened"


def branch_taken(url: str, branch: str, head: str, wanted: str) -> str:
    return f"{url} is open from {branch} at {head}, not the run's {wanted}; the branch is taken"


def unnamed_milestone(milestone_id: str) -> str:
    return f"the handoff names no milestone {milestone_id}"


def moved_repository(repository: str, status: int) -> str:
    return (
        f"{repository} has moved or been renamed (GitHub answered {status}); "
        "correct the repository in the handoff"
    )

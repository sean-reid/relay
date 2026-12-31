"""Lines the command line prints to the owner, in the words `relay_domain.words` gives."""

MONTH_AGAIN = "relay holds again while the month's limit is reached"
NOTHING_TO_APPLY = "the run needs no change, so relay has nothing to apply"
STORE_APPLIES = "relay applies it at its next step; until then runs go on"
FINISHES_FIRST = "; the attempt in progress, if any, finishes first"
DAMAGED_PARTS = {
    "record": "its saved state cannot be read",
    "manifest": "its saved handoff cannot be read",
    "records": "some of what is saved for it cannot be read",
}
DAMAGED_PART = "part of it cannot be read"


def applies(after: str, stays: str) -> str:
    return f"relay applies it at its next step{after}; {stays}"


def damaged(run_id: str, unread: str) -> str:
    return f"run {run_id} is damaged: {unread}"

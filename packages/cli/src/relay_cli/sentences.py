"""Lines the command line prints to the owner, in the words `relay_domain.words` gives."""

from relay_domain.commandline import from_checkout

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


def not_publishable(repository: str, listed_as: str | None = None) -> str:
    waits = "A run submitted before that does its work, then waits to publish."
    if listed_as is not None:
        return (
            f"relay can't publish to {repository} yet: its list spells it {listed_as}, and the "
            "two must match. Set origin to that spelling and prepare again, or add this one to "
            f"/relay/config/broker_repositories. {waits}"
        )
    return (
        f"relay can't publish to {repository} yet. Install the GitHub App on it, then run "
        f"`{from_checkout('cloud up')} --github-allow {repository}` (with your own stack, "
        f"`{from_checkout('cloud finish')} --github-allow {repository}`). {waits}"
    )


def publishing_unchecked(repository: str) -> str:
    return f"couldn't check whether relay may publish to {repository}"

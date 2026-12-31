"""The alerts relay_lifecycle words for the owner, in the words `relay_domain.words` gives."""


def ignored_runs(named: str) -> str:
    return (
        f"relay ignores run {named}: its saved handoff does not match what was uploaded. "
        "Uploading the same bundle again rewrites it."
    )


def dropped_notices(count: str) -> str:
    return (
        f"relay worker did not get {count} to your phone before it slept. It gave up after "
        "repeated failures or the notification service refused them. The ones it gave up on are "
        "tried again the next time relay runs."
    )


def still_powered(since: str) -> str:
    return f"Relay stopped at {since} and the machine has not powered off."

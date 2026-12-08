"""The screen the owner reads before typing the account number."""

from dataclasses import dataclass
from datetime import datetime

from relay_cloud.down_read import Count, History

LOGOUT = "uv run agentctl logout"


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    profile: str | None
    prefix: str
    set_up: datetime | None
    history: History
    disk_gb: int | None
    users: int | None
    settings: int
    worker: bool
    awake: bool | None
    resuming: str | None
    state_bucket: str


def size(number: int) -> str:
    if number < 1000:
        return f"{number} bytes"
    for unit, step in (("KB", 1e3), ("MB", 1e6), ("GB", 1e9), ("TB", 1e12)):
        if number < step * 1000 or unit == "TB":
            value = number / step
            return f"{value:.0f} {unit}" if value >= 10 else f"{value:.1f} {unit}"
    raise AssertionError


def _n(count: Count, noun: str) -> str:
    text = f"{count.number:,} {noun}{'' if count.number == 1 else 's'}"
    return f"more than {text}" if count.more else text


def _history(found: History) -> str:
    if found.runs is None or found.files is None or found.size is None:
        return "Your history: I couldn't count it, and all of it goes."
    files = _n(found.files, "file")
    shown = f"{'more than ' if found.size.more else ''}{size(found.size.number)}"
    return (
        f"Your history: {_n(found.runs, 'run')}, and {files} ({shown}) in the evidence, "
        "inputs and reports buckets."
    )


def render(facts: Facts) -> str:
    profile = f"Profile: {facts.profile}." if facts.profile else "Profile: the default one."
    made = f" Set up by relay-cloud on {facts.set_up:%Y-%m-%d}." if facts.set_up else ""
    out = [
        f"Remove relay from AWS account {facts.account} ({facts.region})",
        f"{profile} Name prefix: {facts.prefix}.{made}",
        "",
    ]
    if facts.resuming:
        out += [
            f"A removal of this install began on {facts.resuming[:10]} and stopped. "
            "This run finishes it.",
            "",
        ]
    out += ["This will delete, for good:", f"  {_history(facts.history)}"]
    if facts.worker:
        disk = f" and its {facts.disk_gb} GB disk" if facts.disk_gb else ""
        out.append(f"  The worker machine{disk}.")
    users = (
        "its users"
        if facts.users is None
        else f"{facts.users} user{'' if facts.users == 1 else 's'}"
    )
    out += [
        f"  The dashboard, the login ({users}) and the control API.",
        "  The alarms, the email notices, the schedule that wakes the worker, and "
        f"{facts.settings} settings.",
        "",
    ]
    if facts.awake:
        out += ["The worker is awake. It may be in the middle of a run, and that run is lost.", ""]
    elif facts.awake is None:
        out += [
            "I couldn't tell whether the worker is awake. If it is, a run in progress is lost.",
            "",
        ]
    out += [
        "Not removed by this version of down:",
        "  The model provider key and any GitHub App key under /relay/secrets/ in Parameter Store.",
        f"  The state bucket {facts.state_bucket}.",
        "  The files under ~/.relay on this computer.",
        "  The GitHub App itself, on GitHub. relay can't delete it.",
        "  Parameter Store's own key, which AWS keeps for free.",
        f"  Your sign-in on this computer. Run `{LOGOUT}`.",
        "",
        "This can't be undone.",
        "It takes up to 25 minutes, and you can run it again if it stops.",
        "",
    ]
    return "\n".join(out)

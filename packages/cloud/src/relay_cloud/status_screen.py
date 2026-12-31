"""The words `status` prints. A line is only as sure as its source: one that could not be read says
so, and is never worded as if it were fine."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from relay_cloud import dns_check
from relay_cloud.status_read import ImageBuildFailed, Machine, Notice, Ran, SignedOut, Unread
from relay_cloud.status_read import when as when_of
from relay_cloud.worker_size import describe
from relay_domain.commandline import from_checkout

LABEL = 12
SIGN_IN = f"`{from_checkout('login')}`"
REASONS = {
    "idle": "it had no work",
    "month": "this month's spend limit is reached",
    "owner": "it is waiting on you",
    "damaged": "the runs it holds are damaged",
}
ALERTS = {
    "no_heartbeat": "the worker stopped reporting",
    "start_failed": "a start of the worker failed",
    "update_failed": "the worker's code update failed",
    "dropped_notices": "some notices were dropped",
}


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    prefix: str
    now: datetime
    owner_email: str
    month_limit: str
    machine: Machine | Unread | None
    worker_off: bool
    worker: Any
    api_version: str | Unread
    newest: str | Unread
    release: str | Unread | None
    behind: tuple[str, int] | Unread | None
    recorded: dict[str, str | None] | Unread
    dashboard: str | None
    dashboard_present: bool | Unread | None
    notices: list[Notice]
    app: tuple[bool, bool] | Unread
    repositories: str | Unread | None
    spend: Any
    ran: Ran | Unread | None = None
    image_build: ImageBuildFailed | Unread | None = None
    domain: str = ""
    domain_live: bool = False
    cname_target: str = ""
    cname_found: str | Unread | None = None


@dataclass(frozen=True)
class Line:
    label: str
    text: list[str]
    problem: bool = False


def when(at: datetime, now: datetime) -> str:
    clock = f"{at:%H:%M} UTC"
    if at.date() == now.date():
        return f"{clock} today"
    if at.date() == (now - timedelta(days=1)).date():
        return f"{clock} yesterday"
    return f"{clock} on {at:%Y-%m-%d}"


def _worker_says(worker: Any, now: datetime) -> tuple[str, bool]:
    if isinstance(worker, Unread):
        return f"Couldn't ask the worker what it is doing: {worker.why}.", True
    if isinstance(worker, SignedOut):
        return f"Couldn't ask the worker what it is doing: {worker.reason}.", True
    state = worker.get("state")
    since, seen = when_of(worker.get("since")), when_of(worker.get("last_seen"))
    if state == "working" and since:
        return f"Awake and working since {when(since, now)}.", False
    if state == "starting" and since:
        late = " It is late." if worker.get("late") else ""
        return f"Starting since {when(since, now)}.{late}", bool(late)
    if state == "silent" and seen:
        return (
            f"Silent. Last heard from {when(seen, now)}. "
            "If it should be awake, check the alarm email.",
            True,
        )
    if state == "none":
        return "Not started yet.", False
    if state == "asleep" and since:
        reason = REASONS.get(str(worker.get("reason")))
        because = f", because {reason}" if reason else ""
        wake = when_of(worker.get("wake_at"))
        wakes = f" It wakes at {when(wake, now)}." if wake else " It wakes when there is work."
        return f"Asleep since {when(since, now)}{because}.{wakes}", worker.get("reason") in (
            "month",
            "damaged",
            "owner",
        )
    return (
        "Couldn't tell what the worker is doing: the API answered with a state I don't know.",
        True,
    )


def _size(found: Machine) -> str:
    volume = f"{found.volume_gb} GB data volume" if found.volume_gb else ""
    if not found.kind:
        return f" It has a {volume}." if volume else ""
    kind = describe(found.kind)
    article = "an" if kind[0] in "aefhilmnorsx" else "a"
    return f" It's {article} {kind}{f' with a {volume}' if volume else ''}."


def _machine_says(found: Machine | Unread | None, now: datetime) -> tuple[str, bool]:
    if found is None:
        return "This install has no worker machine.", True
    if isinstance(found, Unread):
        return f"Couldn't read the machine: {found.why}", True
    if found.state == "gone":
        return "The machine is gone: EC2 no longer knows it.", True
    size = _size(found)
    if found.unread:
        return (
            f"The machine is {found.state}. Couldn't read when it was last heard from "
            f"({found.unread}).{size}",
            True,
        )
    heard = (
        f"Last heard from {when(found.last, now)}."
        if found.last
        else "It has not been heard from since it last started."
    )
    return f"The machine is {found.state}. {heard}{size}", found.state == "terminated"


SAYS = {
    "working": "awake and working",
    "starting": "starting",
    "asleep": "asleep",
    "silent": "silent",
    "none": "not started",
}
OVERLAP = timedelta(minutes=5)


def _disagree(worker: Any, found: Machine | Unread | None, now: datetime) -> str | None:
    """What the API and EC2 say when they cannot both be right. A machine that is stopping or
    pending is mid-change, and a worker that went to sleep a minute ago may not have powered off
    yet; neither is a disagreement."""
    if not isinstance(worker, dict) or not isinstance(found, Machine):
        return None
    state, ec2 = worker["state"], found.state
    odd = (state in ("working", "starting") and ec2 in ("stopped", "terminated", "gone")) or (
        state == "asleep"
        and (ec2 == "running")
        and now - (when_of(worker.get("since")) or now) > OVERLAP
    )
    if not odd:
        return None
    return f"The API says the worker is {SAYS[state]}, and EC2 says the machine is {ec2}. They disagree."


def worker_line(facts: Facts) -> Line:
    if facts.worker_off:
        return Line("Worker", ["No worker was set up."])
    says, bad = _worker_says(facts.worker, facts.now)
    machine, machine_bad = _machine_says(facts.machine, facts.now)
    text = [says, machine]
    clash = _disagree(facts.worker, facts.machine, facts.now)
    if clash:
        text.append(clash)
        bad = True
    alert = facts.worker.get("alert") if isinstance(facts.worker, dict) else None
    if alert:
        at = when_of(alert.get("at"))
        meaning = ALERTS.get(str(alert.get("kind")), "something needs a look")
        text.insert(1, f"Alert: {meaning}{f', since {when(at, facts.now)}' if at else ''}.")
        bad = True
    signed_out = isinstance(facts.worker, SignedOut)
    return Line("Worker", text, bad or machine_bad or signed_out)


UPDATE = f"Run `{from_checkout('cloud update')}`."
LABELS = {
    "api": "API",
    "broker": "token function",
    "lifecycle": "lifecycle function",
    "notify": "notify function",
}


def _main(behind: tuple[str, int] | Unread | None) -> tuple[str, bool]:
    if isinstance(behind, Unread):
        return f"couldn't compare it with main ({behind.why})", True
    if behind is None:
        return "which GitHub's main doesn't have", True
    status, count = behind
    if status == "identical":
        return "level with main", False
    if status == "behind":
        return f"{_count(count, 'commit')} behind main", False
    return f"which GitHub says is {status} against main", True


def _compare(facts: Facts) -> tuple[str, bool]:
    """Which commit each function and the worker run, and whether they agree."""
    found, sha = facts.recorded, facts.release
    if isinstance(found, Unread):
        return f"Couldn't read which commit each function runs ({found.why}).", True
    missing = [LABELS[key] for key in LABELS if key in found and found[key] is None]
    if missing:
        who = (
            f"The {missing[0]}'s commit isn't"
            if len(missing) == 1
            else f"The commits of the {' and the '.join(missing)} aren't"
        )
        return f"{who} recorded. {UPDATE}", True
    parts = {LABELS[key]: str(found[key]) for key in LABELS if key in found}
    if facts.worker_off:
        pass
    elif sha is None:
        return "The worker's release is not set.", True
    elif isinstance(sha, Unread):
        return f"Couldn't read the worker's release: {sha.why}.", True
    else:
        parts["worker"] = sha
    if len(set(parts.values())) > 1:
        shown = ", ".join(f"{name} {commit[:12]}" for name, commit in parts.items())
        return f"Parts run different commits: {shown}. {UPDATE}", True
    commit = next(iter(parts.values()))
    where, bad = _main(facts.behind)
    if len(parts) == 1:
        return f"API at {commit[:12]}, {where}.", bad
    if _other(facts):
        return f"Every function is at {commit[:12]}, {where}.", bad
    return f"Every function and the worker's release at {commit[:12]}, {where}.", bad


def _count(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _other(facts: Facts) -> bool:
    ran = facts.ran
    return (
        not facts.worker_off
        and isinstance(ran, Ran)
        and isinstance(facts.release, str)
        and ran.release != facts.release
    )


def _took(facts: Facts) -> tuple[str, bool] | None:
    """What to say about the release the worker's loop last ran when it is not the one set, or
    could not be read. None when it ran the set one or never ran."""
    ran, sha, machine = facts.ran, facts.release, facts.machine
    if facts.worker_off or not isinstance(sha, str):
        return None
    if isinstance(ran, Unread):
        return f"Couldn't read which release the worker last ran ({ran.why}).", True
    if not isinstance(ran, Ran) or ran.release == sha:
        return None
    old, new = ran.release[:12], sha[:12]
    launched = machine.launched if isinstance(machine, Machine) else None
    if ran.set_at is None or launched is None or not isinstance(machine, Machine):
        return (
            f"The worker last ran {old}, not {new}. I can't tell whether it has started since "
            f"{new} was set.",
            False,
        )
    if launched < ran.set_at:
        return f"The worker last ran {old}. It takes {new} at its next start.", False
    if ran.slept_at >= launched:
        return (
            f"The worker still ran {old} the last time it was on, so its update failed. It "
            "tries again at each start.",
            True,
        )
    if machine.state in ("running", "pending"):
        return (
            f"The worker started after {new} was set and has not gone to sleep since, so I "
            f"can't yet tell whether it took it. It last ran {old}.",
            False,
        )
    return (
        f"The worker started after {new} was set and turned off without recording which "
        f"release it ran, so its update may have failed. It last ran {old}.",
        True,
    )


def versions_line(facts: Facts) -> Line:
    api = (
        f"Couldn't read the API's version ({facts.api_version.why})."
        if isinstance(facts.api_version, Unread)
        else f"API {facts.api_version}."
    )
    latest = (
        f"Couldn't ask GitHub for the newest release ({facts.newest.why})."
        if isinstance(facts.newest, Unread)
        else f"The newest release is {facts.newest}."
    )
    bad = isinstance(facts.api_version, Unread) or isinstance(facts.newest, Unread)
    commits, commits_bad = _compare(facts)
    took = _took(facts)
    if took:
        commits, commits_bad = f"{commits} {took[0]}", commits_bad or took[1]
    return Line("Versions", [f"{api} {latest} {commits}"], bad or commits_bad)


def dashboard_line(facts: Facts) -> Line:
    line = _dashboard_line(facts)
    if facts.domain and facts.domain_live and facts.dashboard:
        record = _record_lines(facts) if facts.cname_target else []
        return Line(line.label, [f"https://{facts.domain}/", *line.text[1:], *record], line.problem)
    if facts.domain and not facts.domain_live:
        waiting = (
            f"Waiting for the certificate for {facts.domain}. Run `{from_checkout('cloud up')}` "
            "to carry on."
        )
        return Line(line.label, [*line.text, waiting], True)
    return line


def _record_lines(facts: Facts) -> list[str]:
    found, host = facts.cname_found, facts.domain
    record = f"CNAME {host} -> {facts.cname_target}"
    if dns_check.points_at(found, facts.cname_target):
        return [f"The DNS record is in place: {record}"]
    if isinstance(found, Unread):
        return [f"Couldn't check the DNS record ({found.why}). It should be {record}"]
    if not found:
        return [f"Check the DNS record: it should be {record}, and {host} doesn't resolve"]
    if found == dns_check.canonical(host):
        return [f"Check the DNS record: it should be {record}, and {host} has no CNAME"]
    return [f"Check the DNS record: it should be {record}, and it points at {found}"]


def _dashboard_line(facts: Facts) -> Line:
    if not facts.dashboard:
        return Line("Dashboard", ["The state records no dashboard address."], True)
    if facts.dashboard_present is None:
        return Line(
            "Dashboard", [facts.dashboard, "The state doesn't record a distribution id."], True
        )
    if isinstance(facts.dashboard_present, Unread):
        return Line(
            "Dashboard",
            [
                facts.dashboard,
                f"Couldn't check that CloudFront has it ({facts.dashboard_present.why}).",
            ],
            True,
        )
    if not facts.dashboard_present:
        return Line(
            "Dashboard",
            [facts.dashboard, "CloudFront has no distribution with the id the state records."],
            True,
        )
    return Line("Dashboard", [facts.dashboard])


def _notice(notice: Notice, owner: str) -> tuple[str, bool]:
    what = "notice" if notice.topic == "notice" else "alarm"
    email = notice.email or owner
    if isinstance(notice.state, Unread):
        return f"Couldn't check the {what} emails ({notice.state.why}).", True
    if notice.state == "confirmed":
        return f"{email} has confirmed the {what} emails.", False
    if notice.state == "pending":
        return (
            f"The {what} emails to {email} are NOT confirmed: open the message from AWS and "
            "click Confirm.",
            True,
        )
    return f"The {what} topic has no email subscription.", True


def notices_line(facts: Facts) -> Line:
    if not facts.notices:
        return Line("Notices", ["The state records no notice topic."], True)
    said = [_notice(n, facts.owner_email) for n in facts.notices]
    return Line("Notices", [" ".join(text for text, _ in said)], any(bad for _, bad in said))


def app_line(facts: Facts) -> Line:
    if isinstance(facts.app, Unread):
        return Line("GitHub App", [f"Couldn't check Parameter Store ({facts.app.why})."], True)
    has_id, has_key = facts.app
    if not (has_id or has_key):
        return Line(
            "GitHub App",
            [
                f"No GitHub App is stored. Until one is, relay can't open pull requests by itself. Run `{from_checkout('cloud up')}` to set one up."
            ],
            True,
        )
    if has_id != has_key:
        missing = "key" if has_id else "id"
        return Line(
            "GitHub App", [f"Only half of an App is stored: its {missing} is missing."], True
        )
    stored = (
        "An App is stored: its id and key are in Parameter Store. I didn't ask GitHub about it."
    )
    repositories = facts.repositories
    if isinstance(repositories, Unread):
        return Line(
            "GitHub App",
            [stored, f"Couldn't read the allowed repositories ({repositories.why})."],
            True,
        )
    names = [part for part in (repositories or "").split(",") if part.strip()]
    allowed = (
        f"Allowed repositories: {', '.join(names)}."
        if names
        else "No repositories are allowed, so every token request is refused."
    )
    return Line("GitHub App", [stored, allowed], not names)


def _unread_reason(found: Any) -> str:
    if isinstance(found, SignedOut):
        return found.reason
    if isinstance(found, Unread):
        return found.why
    return "the API's answer had no total"


def dollars(amount: str) -> str:
    """Whole cents from one cent up, and a plain `less than` below it, so a little spent never
    reads as nothing."""
    try:
        value = Decimal(amount)
        if 0 < value < Decimal("0.01"):
            return "less than $0.01"
        return f"${value.quantize(Decimal('0.01'), ROUND_HALF_UP)}"
    except InvalidOperation:
        return f"${amount}"


def spend_line(facts: Facts) -> Line:
    spend, limit = facts.spend, facts.month_limit
    if not isinstance(spend, dict) or "settled_usd" not in spend:
        return Line(
            "Spend",
            [
                f"Couldn't read this month's spend: {_unread_reason(spend)}. The limit is set to {dollars(limit)}."
            ],
            True,
        )
    held = spend.get("held_usd")
    in_hand = (
        f" ({dollars(held)} held for work in progress)" if held and dollars(held) != "$0.00" else ""
    )
    cap = spend.get("limit_usd") or limit
    unusable = int(spend.get("unusable") or 0)
    low = (
        f" {_count(unusable, 'record')} couldn't be read, so the total may be low."
        if unusable
        else ""
    )
    text = (
        f"{dollars(spend['settled_usd'])} of {dollars(str(cap))} model spend this month"
        f"{in_hand}.{low}"
    )
    return Line("Spend", [text], bool(unusable))


def images_line(facts: Facts) -> Line | None:
    failed = facts.image_build
    if failed is None:
        return None
    if isinstance(failed, Unread):
        return Line(
            "Images", [f"Couldn't read whether the last image build failed ({failed.why})."], True
        )
    at = f" at {when(failed.at, facts.now)}" if failed.at else ""
    return Line(
        "Images",
        [
            f"The last image build failed{at}: {failed.reason}. The worker gets no images "
            "until the next update."
        ],
        True,
    )


def lines(facts: Facts) -> list[Line]:
    return [
        worker_line(facts),
        versions_line(facts),
        *filter(None, [images_line(facts)]),
        dashboard_line(facts),
        notices_line(facts),
        app_line(facts),
        spend_line(facts),
    ]


def render(facts: Facts) -> tuple[str, bool]:
    """The screen, and whether anything on it needs the owner or could not be read."""
    found = lines(facts)
    out = [f"relay in account {facts.account}, {facts.region} (prefix {facts.prefix})", ""]
    for line in found:
        for index, text in enumerate(line.text):
            out.append(f"{line.label if index == 0 else '':<{LABEL}}{text}")
    if isinstance(facts.worker, SignedOut):
        out += [
            "",
            f"Sign in to see the worker's state and the month's spend: {SIGN_IN}",
        ]
    out += ["", f"Checked at {facts.now:%H:%M} UTC. Nothing in AWS was changed."]
    return "\n".join(out), any(line.problem for line in found)

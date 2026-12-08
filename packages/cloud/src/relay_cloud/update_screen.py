"""What `update` says before the owner types yes, and what it reads back at the end."""

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass

from relay_cloud import parts, worker_release
from relay_cloud.costs import cost_lines
from relay_cloud.plans import Plan
from relay_cloud.release import REPOSITORY
from relay_cloud.survey import Function, Site, Survey

TOKEN_CHECK = (
    "I then invoke it for a run that does not exist. It must answer that there is no such run, "
    "which shows that it starts and reads the table. That is all the check proves."
)
SETTLED_CHECK = "I then check that it is active and that its update went through."
API_CHECK = "I then request /health, which must answer 200 with a version."
BACK = " If it fails, I move the live alias back."
SHARED = (
    " If it fails, I move the live alias back, and the lifecycle and notify functions with it, "
    "since they run its package."
)


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    profile: str | None
    caller: str
    head: str
    installed: str | None
    plan: Plan
    survey: Survey
    sizes: Mapping[str, int]
    backwards: tuple[tuple[str, str], ...] = ()
    unknown: tuple[str, ...] = ()
    unsure: tuple[tuple[str, str], ...] = ()


def short(sha: str) -> str:
    """A function's code hash as the hex digest, 12 characters of it."""
    try:
        return base64.b64decode(sha, validate=True).hex()[:12]
    except (binascii.Error, ValueError):
        return sha[:12]


def megabytes(size: int) -> str:
    return f"{size / 1048576:.1f} MB"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _infrastructure(facts: Facts) -> list[str]:
    plan = facts.plan
    lines = [
        f"Infrastructure: {len(plan.of('create'))} to create, {len(plan.of('update'))} to "
        "update in place, 0 to delete."
    ]
    for verb, found in (("Creates", plan.of("create")), ("Updates", plan.of("update"))):
        for address in found[:8]:
            attributes = ", ".join(plan.changed.get(address, [])[:6])
            lines.append(f"  {verb} {address}" + (f" ({attributes})" if attributes else ""))
        if len(found) > 8:
            lines.append(f"  and {len(found) - 8} more {verb.lower()}")
    lines.append(
        f"  The plan is applied against the packages in the state bucket, so I first upload the "
        f"API package ({megabytes(facts.sizes[parts.API])}) and the token function's package "
        f"({megabytes(facts.sizes[parts.BROKER])}) there, in parts."
    )
    return lines


def _function(item: Function, facts: Facts) -> str:
    part = item.part
    where = f"{part.label} {item.name}"
    if item.current:
        what = "publish its current settings as a new version and move its live alias to it."
    else:
        size = megabytes(facts.sizes[part.package])
        what = (
            f"publish this commit's package ({size}) as a new version and move its live alias "
            f"from version {item.served.version} to it."
        )
    if part.resource == "broker":
        return f"{where}: {what} {TOKEN_CHECK}{BACK}"
    if part.resource == "api":
        return f"{where}: {what} {API_CHECK}{SHARED}"
    return f"{where}: {what} {SETTLED_CHECK}{BACK}"


def _dashboard(facts: Facts) -> str:
    site = facts.survey.site
    did = []
    if site.puts:
        did.append(f"upload {_count(site.puts, 'file')}")
    if site.deleted:
        did.append(f"remove {_count(site.deleted, 'file')} this build no longer has")
    if site.invalidate and not did:
        return "Dashboard: clear its cache, since the last upload was not followed by one."
    return f"Dashboard: {' and '.join(did)}, then clear its cache."


def _worker_step(facts: Facts) -> str | None:
    machine = facts.survey.machine
    if machine.next_start == facts.head:
        return None
    return (
        f"Worker release: set {worker_release.PARAMETER} to {facts.head[:12]}, just before the "
        f"API moves. It is {(machine.next_start or 'not set')[:12]} now. If the API fails, I "
        "put it back."
    )


def changes(facts: Facts) -> list[str]:
    """The numbered changes, in the order they are made."""
    found: list[str] = []
    if not facts.plan.empty:
        found += _infrastructure(facts)
    for item in facts.survey.functions:
        if item.part.resource == "api" and (step := _worker_step(facts)):
            found.append(step)
        if item.moves:
            found.append(_function(item, facts))
    if facts.survey.site.behind:
        found.append(_dashboard(facts))
    if facts.survey.machine.recorded != facts.head:
        found.append(
            f"Settings: record release {facts.head[:12]} in the state bucket's settings file."
        )
    return found


def _numbered(lines: list[str]) -> list[str]:
    out: list[str] = []
    number = 0
    for line in lines:
        if line.startswith("  "):
            out.append(f"     {line.strip()}")
            continue
        number += 1
        out.append(f"  {number}. {line}")
    return out


def _installed_line(facts: Facts) -> str:
    if facts.survey.machine.absent:
        return "This install has no worker machine, so there is no worker release to move."
    return f"The worker's release is {(facts.installed or 'not set')[:12]} now."


def _backwards(facts: Facts) -> list[str]:
    lines = []
    if facts.backwards:
        went = ", ".join(f"the {name} from {commit[:12]}" for name, commit in facts.backwards)
        lines.append(
            f"I am going back, because you passed --allow-older: {went}, to {facts.head[:12]}. "
            "Older code may not read what newer code wrote."
        )
    if facts.unsure:
        held = ", ".join(f"the {name} run {commit[:12]}" for name, commit in facts.unsure)
        lines.append(
            f"This checkout does not hold {held}, so I can't tell whether moving them to "
            f"{facts.head[:12]} goes back. --allow-older moves them anyway."
        )
    if facts.unknown:
        many = len(facts.unknown) > 1
        lines.append(
            f"I can't tell which commit the {' and the '.join(facts.unknown)} "
            f"{'run' if many else 'runs'}, since {'their code is' if many else 'its code is'} not "
            f"one I recorded. {'They' if many else 'It'} might run newer code than "
            f"{facts.head[:12]}, and moving {'them' if many else 'it'} could take "
            f"{'them' if many else 'it'} backwards. {'They move' if many else 'It moves'} to "
            "it if you type yes."
        )
    return lines


def render(facts: Facts) -> str:
    who = facts.profile or "the default credentials"
    head = facts.head[:12]
    lines = [
        "",
        f"Account {facts.account}, region {facts.region}, using {who} ({facts.caller}).",
        "",
        f"I will bring this install to commit {head} of github.com/{REPOSITORY} main. Every part "
        "moves to that one commit, and there is no option to leave one behind.",
        _installed_line(facts),
        *_backwards(facts),
        "",
        "I will make these changes, in this order:",
        *_numbered(changes(facts)),
        "",
        "The token function and the lifecycle function read the manifest of a run, so they "
        "move before the API, which is the only way a manifest gets in. The notify function "
        "runs the API's package and goes with them. The worker's release is set just before the "
        "API moves, so a run submitted to the new API cannot start the worker on the old "
        "release. The dashboard goes last.",
        "",
        "I will not start, stop or replace the worker machine. It takes the new release the "
        "next time it starts, and a run in progress is not touched. The provider key, the "
        "GitHub App and the answers you gave `up` stay as they are.",
        "",
        "Cost:",
        *[f"  {line}" for line in cost_lines([facts.plan])],
        "",
        "Nothing has been changed in AWS so far.",
    ]
    return "\n".join(lines)


def _function_line(item: Function, head: str) -> str:
    where = f"{item.part.label} {item.name}"
    served = f"version {item.served.version}, code {short(item.served.sha)}"
    if not item.current:
        return f"{where}: BEHIND. It serves {served}, which is not this commit's package."
    if item.settings_pending:
        return f"{where}: BEHIND. {served}, but its settings changed and its live alias still serves the old ones."
    if item.problem is not None:
        return f"{where}: FAILING its check: {item.problem}. {served}, this commit's package."
    return f"{where}: {served}, this commit's package."


def _machine_lines(survey: Survey, head: str) -> list[str]:
    machine = survey.machine
    if machine.absent:
        return ["Worker: this install has none. `uv run relay-cloud up` adds one."]
    lines = []
    if machine.next_start != head:
        lines.append(
            f"Worker: BEHIND. It takes {(machine.next_start or 'no release')[:12]} at its next "
            "start, not this commit."
        )
    else:
        lines.append(f"Worker: it takes {head[:12]}, this commit, at its next start.")
    if machine.unread:
        lines.append("  I couldn't read which release its loop last ran.")
    elif machine.ran is None:
        lines.append("  Its loop has not recorded a release yet.")
    elif machine.ran[:12] != head[:12]:
        lines.append(
            f"  Its loop last ran {machine.ran[:12]}, which is behind this commit until the "
            "machine next starts."
        )
    else:
        lines.append(f"  Its loop last ran {machine.ran[:12]}, this commit.")
    if machine.recorded != head:
        lines.append(
            f"Settings file: BEHIND. It records release {machine.recorded[:12] or 'none'}."
        )
    return lines


def _dashboard_gap(site: Site) -> str:
    needs = []
    if site.puts:
        needs.append(f"{_count(site.puts, 'file')} uploaded")
    if site.deleted:
        needs.append(f"{_count(site.deleted, 'file')} removed")
    if site.invalidate:
        needs.append("its cache cleared")
    return f"It needs {' and '.join(needs)} to match this commit's build."


def behind(survey: Survey, head: str) -> list[str]:
    """The parts that are not at the commit, apart from the machine's own running release."""
    found = [f"{f.part.label.lower()} {f.name}" for f in survey.functions if f.behind]
    if survey.site.behind:
        found.append("dashboard")
    if survey.machine.next_start != head:
        found.append("worker release")
    if survey.machine.recorded != head:
        found.append("settings file")
    return found


def failing(survey: Survey) -> list[Function]:
    return [f for f in survey.functions if f.failing]


def _way_out(item: Function) -> str:
    where = f"{item.part.label} {item.name}"
    text = (
        f"{where} serves this commit's package and fails its check, so running update again "
        "would change nothing: the code is already this commit's."
    )
    if item.previous:
        return (
            f"{text} To put its live alias back on version {item.previous}, run: aws lambda "
            f"update-alias --function-name {item.name} --name live --function-version "
            f"{item.previous}"
        )
    return f"{text} It has no earlier version to go back to. Look at its logs."


def readback(survey: Survey, head: str) -> list[str]:
    lines = [f"What each part runs now, against commit {head[:12]}:"]
    for item in survey.functions:
        text = _function_line(item, head)
        if item.part.resource == "api" and survey.api_version and item.problem is None:
            text += f" /health reports version {survey.api_version}."
        lines.append(f"  {text}")
    site = survey.site
    if site.behind:
        lines.append(f"  Dashboard: BEHIND. {_dashboard_gap(site)}")
    else:
        lines.append("  Dashboard: its files match this commit's build.")
    lines += [f"  {line}" for line in _machine_lines(survey, head)]
    late = behind(survey, head)
    broken = failing(survey)
    if late:
        lines.append(
            f"{_count(len(late), 'part')} behind {head[:12]}: {', '.join(late)}. Run "
            "`uv run relay-cloud update` again."
        )
    lines += [_way_out(item) for item in broken]
    if not late and not broken:
        tail = (
            "."
            if survey.machine.absent
            else ", except that the worker machine takes it at its next start."
        )
        lines.append(f"Everything is at {head[:12]}{tail}")
    return lines

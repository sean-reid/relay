"""What `update` says before the owner types yes, and what it reads back at the end."""

from dataclasses import dataclass

from relay_cloud import advice as advice_settings
from relay_cloud import sentences
from relay_cloud.advice import text as advice_text
from relay_cloud.costs import KNOWN, cost_lines
from relay_cloud.hourly_limit import DEFAULT, change
from relay_cloud.plans import Plan, moves_text
from relay_cloud.survey import Function, Site, Survey
from relay_cloud.worker_size import Resize, resize_rows
from relay_domain.commandline import from_checkout

WIDTH = 20


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    profile: str | None
    caller: str
    head: str
    plan: Plan
    survey: Survey
    backwards: tuple[tuple[str, str], ...] = ()
    unknown: tuple[str, ...] = ()
    unsure: tuple[tuple[str, str], ...] = ()
    gone: str | None = None
    dashboard_domain: str = ""
    dashboard_domain_live: bool = False
    resize: Resize | None = None
    advice_was: tuple[str, ...] = ()
    advice: tuple[str, ...] = ()
    token_limit_was: int = DEFAULT
    token_limit: int = DEFAULT
    advice_scope_was: advice_settings.Scope = advice_settings.UNSET
    advice_scope: advice_settings.Scope = advice_settings.UNSET


def moves_row(count: int) -> str:
    return moves_text(count)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _row(label: str, text: str) -> str:
    return f"  {label:<{WIDTH}}{text}"


def _infrastructure(plan: Plan) -> list[str]:
    counts = f"{len(plan.of('update'))} to update, {len(plan.of('create'))} to create, 0 to delete"
    rows = [_row("Infrastructure", counts)]
    for found in (plan.of("create"), plan.of("update")):
        for address in found[:8]:
            attributes = ", ".join(plan.changed.get(address, [])[:6])
            rows.append(_row("", address + (f" ({attributes})" if attributes else "")))
        if len(found) > 8:
            rows.append(_row("", f"and {len(found) - 8} more"))
    return rows


def _site(site: Site) -> str:
    did = []
    if site.puts:
        did.append(_count(site.puts, "file"))
    if site.deleted:
        did.append(f"{site.deleted} removed")
    return ", ".join(did) if did else "cache clear"


def rows(facts: Facts) -> list[str]:
    """What changes, one row each, in the order it is made."""
    found: list[str] = []
    head = facts.head[:12]
    if facts.plan.moved:
        found.append(_row("Addresses", moves_row(facts.plan.moved)))
    if not facts.plan.empty or any(item.stale_code for item in facts.survey.functions):
        found.append(_row("Packages", "uploaded to the state bucket first"))
    if not facts.plan.empty:
        found += _infrastructure(facts.plan)
    if facts.resize is not None:
        found += [_row(label, text) for label, text in resize_rows(facts.resize)]
    if facts.advice != facts.advice_was:
        found.append(
            _row(
                "Advice repositories",
                f"{advice_text(facts.advice_was)} -> {advice_text(facts.advice)}",
            )
        )
    found += [
        _row(label, said)
        for label, said in advice_settings.changes(facts.advice_scope, facts.advice_scope_was)
    ]
    if facts.token_limit != facts.token_limit_was:
        found.append(_row("Token limit", change(facts.token_limit_was, facts.token_limit)))
    machine = facts.survey.machine
    for item in facts.survey.functions:
        if item.part.resource == "api" and machine.next_start != facts.head:
            found.append(
                _row(
                    "Worker release",
                    f"{(machine.next_start or 'not set')[:12]} -> {head}, from its next start",
                )
            )
        if item.moves:
            if not item.current:
                text = f"commit {(item.record or 'unknown')[:12]} -> {head}"
            elif item.rejected:
                text = "sent again, to replace the code its last deploy left behind"
            else:
                text = "new settings go live"
            found.append(_row(item.part.label, text))
    if facts.survey.site.behind:
        found.append(_row("Dashboard", _site(facts.survey.site)))
    return found


def changes(facts: Facts) -> list[str]:
    """What there is to do. Empty when every part is already at the commit."""
    found = rows(facts)
    if facts.survey.machine.recorded != facts.head:
        found.append(
            _row("Settings file", f"notes that the worker takes release {facts.head[:12]}")
        )
    return found


def _warnings(facts: Facts) -> list[str]:
    lines = []
    if facts.backwards:
        went = ", ".join(f"the {name} from {commit[:12]}" for name, commit in facts.backwards)
        lines.append(
            f"Going back, because you passed --allow-older: {went}. "
            "Older code may not read what newer code wrote."
        )
    for name, commit in facts.unsure:
        lines.append(
            f"{sentences.here(start=True)} does not hold {commit[:12]}, which the {name} runs, so I can't "
            "tell whether this goes back. --allow-older moves it anyway."
        )
    if facts.gone:
        lines.append(facts.gone)
    if facts.unknown:
        lines.append("A part with an unknown commit could be running newer code than this.")
    for item in failing(facts.survey):
        lines.append(
            f"The {_name(item)} runs this commit but fails its check ({item.problem}). This "
            "update won't repair it."
        )
    for item in unchecked(facts.survey):
        lines.append(
            f"The {_name(item)} could not be checked ({item.unasked}). This update won't change that."
        )
    if any(item.moves for item in facts.survey.functions):
        lines.append("Each function is checked after it moves and put back if the check fails.")
    lines.append(
        "The worker isn't started, and your keys, GitHub App and answers stay as they are."
    )
    unknown_cost = any(kind not in KNOWN for kind in facts.plan.types.values())
    if facts.plan.of("create") or unknown_cost:
        lines += ["Cost:", *[f"  {line}" for line in cost_lines([facts.plan])]]
    elif facts.resize is None:
        lines.append("This adds no monthly cost.")
    return lines


def _address(facts: Facts) -> list[str]:
    host = facts.dashboard_domain
    if not host:
        return []
    if facts.dashboard_domain_live:
        return [f"The dashboard is served on your own host name, https://{host}/."]
    return [
        f"The dashboard's host name {host} is waiting for its certificate, so the dashboard is "
        f"still on its CloudFront address. Run `{from_checkout('cloud up')}` to carry on with it."
    ]


def render(facts: Facts) -> str:
    who = facts.profile or "the default credentials"
    lines = [
        "",
        f"Account {facts.account}, region {facts.region}, using {who} ({facts.caller}).",
        "",
        sentences.bringing(facts.head),
    ]
    if facts.survey.machine.absent:
        lines.append("This install has no worker machine.")
    lines += _address(facts)
    lines += [
        "",
        *changes(facts),
        "",
        *_warnings(facts),
        "",
        "Nothing has been changed in AWS so far.",
    ]
    return "\n".join(lines)


def _function_line(item: Function, head: str) -> str:
    where = item.part.label
    if not item.current:
        runs = item.record[:12] if item.record else "an unknown commit"
        return _row(where, f"BEHIND, runs {runs}")
    if item.rejected:
        return _row(where, "BEHIND, its latest code is not the live one")
    if item.settings_pending:
        return _row(where, "BEHIND, its new settings are not live")
    if item.problem is not None:
        return _row(where, f"FAILING its check: {item.problem}")
    if item.unasked is not None:
        return _row(where, f"couldn't be checked: {item.unasked}")
    return _row(where, f"at {head[:12]}")


def _machine_lines(survey: Survey, head: str) -> list[str]:
    machine = survey.machine
    if machine.absent:
        return [_row("Worker", f"none; `{from_checkout('cloud up')}` adds one")]
    if machine.next_start != head:
        lines = [
            _row(
                "Worker release",
                f"BEHIND, takes {(machine.next_start or 'no release')[:12]} at its next start",
            )
        ]
    else:
        ran = (
            f"; its loop last ran {machine.ran[:12]}"
            if machine.ran and machine.ran[:12] != head[:12]
            else ""
        )
        lines = [_row("Worker release", f"{head[:12]}, from its next start{ran}")]
    if machine.recorded != head:
        lines.append(
            _row("Settings file", f"BEHIND, records release {machine.recorded[:12] or 'none'}")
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
    return f"BEHIND, needs {' and '.join(needs)}"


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


def unchecked(survey: Survey) -> list[Function]:
    return [f for f in survey.functions if f.unasked and not f.moves]


def _name(item: Function) -> str:
    return item.part.label if item.part.resource == "api" else item.part.label.lower()


def _failure(item: Function) -> str:
    return (
        f"The {_name(item)} runs this commit but fails its check: {item.problem}. Its logs are "
        f"in /aws/lambda/{item.name}. {sentences.after_a_failed_check()}"
    )


def _unchecked(item: Function) -> str:
    return (
        f"The {_name(item)} could not be checked: {item.unasked}. Run "
        f"`{from_checkout('cloud update')}` again to check it again."
    )


def readback(survey: Survey, head: str) -> list[str]:
    lines = [f"Now, against commit {head[:12]}:"]
    for item in survey.functions:
        lines.append(_function_line(item, head))
    lines.append(
        _row("Dashboard", _dashboard_gap(survey.site) if survey.site.behind else "current")
    )
    lines += _machine_lines(survey, head)
    late = behind(survey, head)
    broken = failing(survey)
    if late:
        lines.append(
            f"{_count(len(late), 'part')} behind {head[:12]}: {', '.join(late)}. Run "
            f"`{from_checkout('cloud update')}` again."
        )
    lines += [_failure(item) for item in broken]
    lines += [_unchecked(item) for item in unchecked(survey)]
    if not late and not broken and not unchecked(survey):
        tail = (
            "."
            if survey.machine.absent
            else ", except that the worker machine takes it at its next start."
        )
        lines.append(f"Everything is at {head[:12]}{tail}")
    return lines

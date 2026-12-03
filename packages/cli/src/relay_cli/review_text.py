"""The review screen as plain text, wrapped at 100 columns, from the data `review.build` returns."""

import shlex
import textwrap
from typing import Any

WIDTH = 100
INDENT = "  "
PUBLISH = {
    True: "Nothing is merged. A pull request is opened at once, once the run's checks pass.",
    False: "Nothing is merged. A pull request is opened only when you ask for one.",
}


def _wrap(text: str, first: str = "", rest: str | None = None) -> list[str]:
    rest = first if rest is None else rest
    out: list[str] = []
    for paragraph in text.splitlines() or [""]:
        out += textwrap.wrap(
            paragraph,
            WIDTH,
            initial_indent=first if not out else rest,
            subsequent_indent=rest,
            break_long_words=False,
            break_on_hyphens=False,
        ) or [first if not out else rest]
    return out


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _field(label: str, value: str) -> list[str]:
    return _wrap(f"{label}: {value}", INDENT, INDENT * 2)


def _task(task: dict[str, Any]) -> list[str]:
    tier = task["tier"]
    if tier is None:
        route = f"{task['route_policy']} (no tier limits)"
    else:
        route = f"{task['route_policy']}, tier {tier['name']}, up to {tier['max_turns']} turns"
    if task["chosen_by"]:
        route += f", chosen by {task['chosen_by']}"
    lines = [f"task {task['id']}  {task['kind']}"]
    if task["strength"]:
        lines += _field("strength", f"{task['strength']}, {task['strength_reason']}")
    lines += _wrap(f"goal: {task['goal']}", INDENT, INDENT * 2)
    lines += _field("depends on", ", ".join(task["depends_on"]) or "none")
    lines += _field("writable", ", ".join(task["writable_paths"]))
    lines += _field("environment", task["environment"])
    lines += _field("route", route)
    lines += _field("model budget", f"${task['model_budget_usd']}")
    lines += _field("attempts allowed", str(task["attempts_allowed"]))
    for check in task["checks"]:
        state = (
            f"{check['classification']}, {check['strength']}"
            if check["classification"]
            else "not proven"
        )
        line = f"check {check['id']}  {check['kind']}  {state}"
        if check["caution"]:
            line += f"; caution: {check['caution']}"
        lines += _wrap(line, INDENT, INDENT * 2)
    return lines


def _proof(proof: dict[str, Any], steps: list[str]) -> list[str]:
    lines: list[str] = []
    if proof["state"] == "other_handoff":
        lines += _wrap("The scoping record describes another handoff, so it is ignored:")
        lines += [line for reason in proof["reasons"] for line in _wrap(reason, INDENT, INDENT * 2)]
    if proof["state"] != "current":
        lines += _wrap("This handoff has not been proved. To prove it, run:")
        lines += [f"{INDENT}{step}" for step in steps]
        lines += [f"{INDENT}agentctl prepare <same directory>"]
    return lines


def _money(money: dict[str, Any]) -> list[str]:
    line = (
        f"model ${money['model_usd']} (reserve ${money['verification_reserve_usd']}), "
        f"compute ${money['compute_usd']}, other ${money['other_usd']}"
    )
    over = "over" if money["over_approval_line"] else "not over"
    return [
        *_wrap(line, INDENT, INDENT * 2),
        f"{INDENT}gross ceiling ${money['gross_ceiling_usd']}, {over} the ${money['approval_line_usd']} "
        "approval line",
    ]


def _open(found: dict[str, Any]) -> list[str]:
    lines = [
        line
        for item in found["decisions"]
        for line in _wrap(
            f"blocks submit: decision {item['id']} is still open: {item['summary']}",
            INDENT,
            INDENT * 2,
        )
    ]
    lines += [
        line for item in found["problems"] for line in _wrap(f"problem: {item}", INDENT, INDENT * 2)
    ]
    lines += [
        line for item in found["warnings"] for line in _wrap(f"warning: {item}", INDENT, INDENT * 2)
    ]
    return lines or [f"{INDENT}none"]


def _section(title: str, body: list[str]) -> list[str]:
    return ["", title.upper(), *body]


def render(data: dict[str, Any]) -> str:
    """The screen, or the reasons there is none."""
    directory = data["directory"]
    if data["status"] == "not_current":
        lines = [f"not current: {reason}" for reason in data["reasons"]]
        lines += [f"prepare reported: {item}" for item in data["prepare_problems"]]
        lines.append(f"run agentctl prepare {shlex.quote(directory)} and review again")
        return "\n".join(line for text in lines for line in _wrap(text)) + "\n"
    where, pub, agree = data["where"], data["publication"], data["agreeing"]
    kind = "a checkpoint of uncommitted work" if where["checkpoint"] else "the committed tree"
    lines = [f"REVIEW  {directory}"]
    lines += _section(
        "What and where",
        [
            f"{INDENT}project {where['project']}, repository {where['repository']}, "
            f"target branch {where['target_branch']}",
            f"{INDENT}source {where['commit'][:12]} ({where['commit']}), {kind}",
            f"{INDENT}bundle hash {where['content_sha256']}",
            f"{INDENT}brief {where['brief']['path']}, {where['brief']['bytes']} bytes",
        ],
    )
    lines += _section(
        "Proof",
        _proof(data["proof"], data["prove_steps"])
        or [f"{INDENT}scoping record is current; strengths are on each task"],
    )
    lines += _section("Tasks", [line for task in data["tasks"] for line in [*_task(task), ""]][:-1])
    lines += _section("Money", _money(data["money"]))
    lines += _section(
        "Publication",
        [
            *_wrap(PUBLISH[pub["opens_pull_request_at_once"]], INDENT, INDENT),
            f"{INDENT}deadline {_count(pub['deadline_hours'], 'hour')}, one attempt at most "
            f"{_count(pub['max_attempt_hours'], 'hour')}",
        ],
    )
    lines += _section("Open questions", _open(data["open"]))
    lines += _section("Advice", _wrap(data["advice"].capitalize() + ".", INDENT, INDENT))
    tiers = ", ".join(agree["tiers"])
    lines += _section(
        "You are agreeing to",
        [
            f"{INDENT}{_count(agree['tasks'], 'task')}",
            f"{INDENT}tiers: {tiers}",
            f"{INDENT}ceiling ${agree['gross_ceiling_usd']}",
            f"{INDENT}publication: {agree['publication']}",
            f"{INDENT}{_count(agree['weak_or_unproven_tasks'], 'weak or unproven task')}",
            "",
            f"{INDENT}agentctl submit {shlex.quote(directory)}",
        ],
    )
    return "\n".join(lines) + "\n"

"""The review screen as plain text, wrapped at 100 columns, from the data `review.build` returns."""

import shlex
import textwrap
from decimal import Decimal
from typing import Any

from relay_domain.carry import UNINSTALLED, UNTRIED
from relay_domain.commandline import PROGRAM, relay_command
from relay_domain.money import format_usd
from relay_domain.proof import TIERS
from relay_domain.text import shown

WIDTH = 100
INDENT = "  "
PUBLISH = (
    "Nothing is merged. A pull request is opened at once, once the run's checks pass.",
    "Nothing is merged. A pull request is opened only when you ask for one.",
)
AUTO_MERGE = "auto_merge_after_checks"
LIST_CAP = 20
HAND_TYPED = "The path holds characters that were not shown; type the command by hand."


def _wrap(text: str, first: str = "", rest: str | None = None) -> list[str]:
    rest = first if rest is None else rest
    out: list[str] = []
    for paragraph in text.splitlines() or [""]:
        indent = first if not out else rest
        out += textwrap.wrap(
            paragraph,
            WIDTH,
            initial_indent=indent,
            subsequent_indent=rest,
            break_long_words=False,
            break_on_hyphens=False,
        ) or [indent]
    return out


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _field(label: str, value: str) -> list[str]:
    return _wrap(f"{label}: {value}", INDENT, INDENT * 2)


def _publish(publication: dict[str, Any]) -> str:
    return PUBLISH[0 if publication["opens_pull_request_at_once"] else 1]


def _task(task: dict[str, Any]) -> list[str]:
    tier = task["tier"]
    if tier is None:
        route = f"{task['route_policy']} (no tier limits)"
    else:
        route = f"{task['route_policy']}, tier {tier['name']}, up to {tier['max_turns']} turns"
    if task["chosen_by"]:
        route += f", chosen by {task['chosen_by']}"
    lines = [f"task {task['id']}  {task['kind']}"]
    if task["refactor"] and task["strength"] == "guard" and not task["unproven"]:
        guards = task["guards"]
        lines += _field("refactor", f"behavior held by {guards} guard{'' if guards == 1 else 's'}")
    if task["change"] and not task["unproven"]:
        guards = task["guards"]
        held = task["snapshot_lines"]
        snapshot = "snapshot held out" if held is None else f"snapshot of {_count(held, 'line')}"
        lines += _field("change", f"{_count(guards, 'guard')}, {snapshot}, reviewed on acceptance")
    if task["unproven"]:
        lines += _field("unproven", task["strength_reason"])
    elif task["strength"]:
        lines += _field("strength", f"{task['strength']}, {task['strength_reason']}")
    if task["fakes"]:
        lines += _field("fakes", task["fakes"])
    lines += _wrong(task["wrong"])
    lines += _mutated(task["mutated"])
    lines += _wrap(f"goal: {task['goal']}", INDENT, INDENT * 2)
    lines += _field("depends on", ", ".join(task["depends_on"]) or "none")
    lines += _field("writable", ", ".join(task["writable_paths"]))
    lines += _field("protected", ", ".join(task["protected_paths"]) or "none")
    lines += _field("environment", task["environment"])
    lines += _field("route", route)
    lines += _field("model budget", f"${task['model_budget_usd']}")
    allowed = str(task["attempts_allowed"])
    if "escalation" in task:
        allowed += f", then {task['escalation']['max_attempts']} on {task['escalation']['to']}"
    lines += _field("attempts allowed", allowed)
    for check in task["checks"]:
        state = (
            f"{check['classification']}, {check['strength']}"
            if check["classification"]
            else "not proven"
        )
        line = f"check {check['id']}  {check['kind']}  {state}"
        if check["rejects"]:
            line += f"  {check['rejects']}"
        if check["wrong"]:
            line += f"  written wrong: {check['wrong']['summary']}"
            line += ", WEAK" if check["wrong"]["weak"] else ""
        if check["caution"]:
            line += f"; caution: {check['caution']}"
        lines += _wrap(line, INDENT, INDENT * 2)
        if check["command"]:
            held = "held out, " if check["held_out"] else ""
            run = f"runs: {check['command']}  ({held}timeout {check['timeout_seconds']}s)"
            lines += _wrap(run, INDENT * 2, INDENT * 3)
        if check["reported_failure"] == "reproduced":
            lines += _wrap("reproduces the reported failure", INDENT * 2, INDENT * 3)
        elif check["reported_failure"]:
            note = "must fail with the reported failure; the proof has not shown that it does"
            lines += _wrap(note, INDENT * 2, INDENT * 3)
    return lines


def _wrong(found: dict[str, Any] | None) -> list[str]:
    """What the wrong implementations a cheap model wrote showed about the task."""
    if found is None:
        return []
    row = f"{found['made']} written, {found['rejected']} rejected by a check"
    if found["reading"]:
        row += f", reads {found['reading'].upper()}"
    spent = ("up to " if found["estimated"] else "") + f"${found['spent_usd']}"
    lines = _field("wrong code", f"{row} (spent {spent})")
    lines += [line for flag in found["flags"] for line in _wrap(flag, INDENT * 2, INDENT * 3)]
    return lines


def _mutated(found: dict[str, Any] | None) -> list[str]:
    """What single edits to the reference solution showed about the task."""
    if found is None:
        return []
    if found["omitted"]:
        return _field("mutations", f"left out: {found['omitted']}")
    row = (
        f"{found['made']} run, {found['rejected']} rejected, {found['survived']} survived, "
        f"{found['did_not_build']} did not build, {found['timed_out']} timed out"
    )
    lines = _field("mutations", f"{row} ({found['model']}, spent ${found['spent_usd']})")
    lines += _field("  against", found["reference"] or "an unrecorded reference")
    lines += _field("  counted", ", ".join(found["counted"]) or "none")
    lines += _field("  ignored", ", ".join(found["ignored"]) or "none")
    lines += [line for flag in found["flags"] for line in _wrap(flag, INDENT * 2, INDENT * 3)]
    for item in found["patches"]:
        lines.append(f"{INDENT * 2}{item['label']}" + (" (cut short)" if item["cut"] else ""))
        lines += [f"{INDENT * 3}{line}" for line in item["patch"].splitlines()]
    if found["unquoted"]:
        lines.append(f"{INDENT * 2}rules not found in the brief or a context file:")
        lines += [f"{INDENT * 3}{quote}" for quote in found["unquoted"]]
    return lines


def _proof(proof: dict[str, Any], steps: list[str], prepare: str) -> list[str]:
    if proof["state"] == "current" and proof["proven"] is False:
        lines = _wrap(
            "scoping record is current, but the proof did NOT prove this handoff. "
            "These tasks are unproven:",
            INDENT,
        )
        for item in proof["unproven_tasks"]:
            lines += _wrap(f"task {item['id']}: {item['reason']}", INDENT * 2, INDENT * 3)
        return lines
    if proof["state"] == "current":
        return [f"{INDENT}scoping record is current; strengths are on each task"]
    lines = []
    if proof["state"] == "other_handoff":
        lines += _wrap("The scoping record describes another handoff, so it is ignored:", INDENT)
        lines += [line for reason in proof["reasons"] for line in _wrap(reason, INDENT * 2)]
    lines += _wrap("This handoff has not been proved. To prove it, run:", INDENT)
    lines += [f"{INDENT * 2}{step}" for step in steps]
    lines.append(f"{INDENT * 2}{prepare} again")
    return lines


def _authoring(found: dict[str, Any] | None) -> list[str]:
    if found is None:
        return []
    held = f" ({found['held_out_checks']} held out)" if found["held_out_checks"] else ""
    guards = f", {_count(found['guards'], 'guard')}" if found["guards"] else ""
    lines = found["lines"]
    counted = "lines couldn't be counted" if lines is None else _count(lines, "line")
    parts = [f"{_count(found['checks'], 'check')}{held}{guards}", counted]
    if found["scoped_proofs"] is not None:
        parts.append(_count(found["scoped_proofs"], "scoped proof"))
        parts.append(f"at most {found['minutes_since_first_init']} min since the first init")
    return _wrap("authoring: " + ", ".join(parts), INDENT)


def _traced(checks: list[dict[str, Any]]) -> str:
    return ", ".join(f"{c['id']} (held out)" if c["held_out"] else c["id"] for c in checks)


def _vetting(found: dict[str, Any], directory: str) -> list[str]:
    if found["state"] == "absent":
        return _wrap(
            f"Not vetted. {relay_command('vet')} {shlex.quote(directory)} traces each requirement "
            "to the checks that cover it.",
            INDENT,
        )
    if found["state"] == "stale":
        lines = _wrap("The trace describes another handoff, so it is ignored:", INDENT)
        lines += [line for why in found["reasons"] for line in _wrap(why, INDENT * 2)]
        return lines + _wrap(f"Not vetted; run {relay_command('vet')} again.", INDENT)
    if not found["requirements_listed"]:
        return _wrap("No requirements listed in the spec, so nothing is traced.", INDENT)
    lines = _wrap(
        "Requirements belong to the whole handoff; each task shows the ones its checks cover.",
        INDENT,
    )
    for task in found["tasks"]:
        if not (task["requirements"] or task["untraced"]):
            continue
        lines.append(f"{INDENT}task {task['id']}")
        width = max((len(item["id"]) for item in task["requirements"]), default=0)
        for item in task["requirements"]:
            row = f"{item['id']:<{width}}  {_traced(item['checks'])}"
            lines += _wrap(row, INDENT * 2, INDENT * 2 + " " * (width + 2))
        for check in task["untraced"]:
            held = " (held out)" if check["held_out"] else ""
            note = f"UNTRACED check {check['id']}{held} covers no requirement"
            lines += _wrap(note, INDENT * 2, INDENT * 3)
    lines += [
        line
        for item in found["uncovered"]
        for line in _wrap(
            f"NOT COVERED requirement {item['id']}: {item['text']}", INDENT, INDENT * 2
        )
    ]
    if not found["flags"]:
        lines.append(f"{INDENT}every requirement has a check, and every check covers a requirement")
    return lines


def _attempt_lines(attack: dict[str, Any] | None) -> list[str]:
    """What a cheap model made of the statement and its negation, the strongest finding first."""
    if attack is None:
        return []
    proof, negation = attack["proof"], attack["negation"]
    cost = f"spent ${format_usd(Decimal(proof['spent_usd']) + Decimal(negation['spent_usd']))}"
    if attack["reading"] == "negation_proved":
        row = (
            f"NEGATION PROVED in {negation['turns']} turns, {negation['proof_lines']} lines: "
            "the statement is false as written"
        )
    elif attack["reading"] == "proved":
        row = (
            f"proved in {proof['turns']} turns, {proof['proof_lines']} lines: likely trivial or "
            "vacuous"
        )
    else:
        row = "neither proved" if attack["reading"] == "neither" else "proofs not tried"
    lines = _wrap(f"{row} ({cost})", INDENT * 2, INDENT * 3)
    if negation["outcome"] == "not_stated":
        said = f"could not state the negation: {negation['detail']}"
        lines += _wrap(said, INDENT * 2, INDENT * 3)
    return lines


def _statements(found: dict[str, Any]) -> list[str]:
    lines = _wrap(
        "Results are advisory: they come from running the statement's file, not from a proof.",
        INDENT,
    )
    for item in found["statements"]:
        lines.append(f"{INDENT}task {item['task']}")
        for label, text in (("source", item["source"]), ("statement", item["statement"])):
            lines += _wrap(f"{label}: {text or 'none given'}", INDENT * 2, INDENT * 3)
        if item["has_hypotheses"] and item["instances"]:
            note = (
                "the statement has hypotheses, so true is the implication and also holds "
                "when they are false; pick arguments that satisfy them"
            )
            lines += _wrap(note, INDENT * 2, INDENT * 3)
        lines += _attempt_lines(item["attack"])
        if not item["instances"]:
            lines.append(f"{INDENT * 2}no instances listed, so the statement was not evaluated")
        elif not item["evaluated"]:
            lines += _wrap(f"NOT EVALUATED: {item['note']}", INDENT * 2, INDENT * 3)
        for one in item["instances"]:
            wanted = "true" if one["expect"] else "false"
            row = f"{one['args']}  expected {wanted}, evaluates {one['result']}"
            if one["disagrees"]:
                row += ", the statement may be mis-formalized"
            elif one["detail"]:
                row += f": {one['detail']}"
            lines += _wrap(row, INDENT * 2, INDENT * 3)
    return lines


def _movers(tasks: list[dict[str, Any]], carry: dict[str, Any]) -> list[str]:
    """Each starting tier with the tasks to be run on it that may move up."""
    carried = {item["id"] for item in carry.get("carried", [])}
    found: dict[str, list[str]] = {}
    for task in tasks:
        if "escalation" in task and task["id"] not in carried:
            found.setdefault(task["tier"]["name"], []).append(task["id"])
    return [
        f"{'task' if len(ids) == 1 else 'tasks'} {', '.join(ids)} on the {tier} tier"
        for tier, ids in found.items()
    ]


def _escalation(
    money: dict[str, Any], tasks: list[dict[str, Any]], carry: dict[str, Any]
) -> list[str]:
    """Who starts where and may move up, and the most that adds to what the run can spend."""
    pool = money.get("escalation")
    if not pool:
        return []
    target = TIERS.get(pool["to"], pool["to"])
    total = f"included in the ${money['gross_ceiling_usd']} ceiling"
    movers = _movers(tasks, carry)
    if not movers:
        text = (
            f"no task left to run can move to the {target} tier, but the ${pool['pool_usd']} "
            f"escalation pool is still {total}"
        )
        return _wrap(text, INDENT, INDENT * 2)
    attempts = next(task["escalation"]["max_attempts"] for task in tasks if "escalation" in task)
    text = (
        f"{' and '.join(movers)} may move to the {target} tier. A task moves once, when it uses "
        "up its attempts or its budget or fails the same way twice, and gets up to "
        f"${pool['task_budget_usd']} and {_count(attempts, 'attempt')} there."
    )
    most = f"Moving up adds at most ${pool['pool_usd']} (the escalation pool), {total}."
    return [*_wrap(f"starts: {text}", INDENT, INDENT * 2), *_wrap(most, INDENT, INDENT * 2)]


def _money(money: dict[str, Any], carry: dict[str, Any], moves: list[str]) -> list[str]:
    line = (
        f"model ${money['model_usd']} (reserve ${money['verification_reserve_usd']}), "
        f"compute ${money['compute_usd']}, other ${money['other_usd']}"
    )
    over = "over" if money["over_approval_line"] else "not over"
    ceiling = (
        f"gross ceiling ${money['gross_ceiling_usd']}, {over} the ${money['approval_line_usd']}"
    )
    return [
        *_wrap(line, INDENT, INDENT * 2),
        *moves,
        f"{INDENT}{ceiling} approval line",
        *_untried(carry),
        *_estimate(money["estimate"]),
    ]


def _untried(found: dict[str, Any]) -> list[str]:
    if not found.get("merge_untried"):
        return []
    return _wrap(UNTRIED, INDENT)


def _carry(found: dict[str, Any]) -> list[str]:
    """The tasks taken over, the ones that run again though the earlier run had them, and the rest."""
    if found["state"] == "absent":
        return []

    def block(title: str, items: list[str]) -> list[str]:
        return [f"{INDENT}{title} ({len(items)})", *(items or [f"{INDENT * 2}none"])]

    carried = [
        line
        for item in found["carried"]
        for line in _wrap(
            f"task {item['id']}: attempt {item['attempt']} of run {item['from_run']}"
            + (f", as task {item['from_task']}" if item["from_task"] != item["id"] else "")
            + (f", ${item['spent_usd']} spent there" if item["spent_usd"] else ""),
            INDENT * 2,
            INDENT * 3,
        )
    ]

    def reasons(items: list[dict[str, Any]]) -> list[str]:
        return [
            line
            for item in items
            for line in _wrap(f"task {item['id']}: {item['reason']}", INDENT * 2, INDENT * 3)
        ]

    splits = [
        line
        for split in found.get("splits", [])
        for line in [
            *_wrap(
                f"task {split['task']} is split by the plan of run {found['from_run']}: {split['summary']}",
                INDENT * 2,
                INDENT * 3,
            ),
            *(
                row
                for sub in split["sub_tasks"]
                for row in _wrap(f"{sub['id']}: {sub['goal']}", INDENT * 3, INDENT * 4)
            ),
        ]
    ]
    spent = f", ${found['spent_usd']} spent there" if found["spent_usd"] else ""
    return [
        *_wrap(
            f"Taken over from run {found['from_run']}{spent}. These are accepted without running.",
            INDENT,
        ),
        *block("CARRIED", carried),
        *(_wrap(UNINSTALLED, INDENT) if carried else []),
        *_untried(found),
        *block("CHANGED", reasons(found["changed"])),
        *block("OPEN", reasons(found["open"])),
        *([f"{INDENT}SPLIT ({len(found['splits'])})", *splits] if splits else []),
    ]


def _notes(found: dict[str, Any]) -> list[str]:
    """The notes the run will use, and the proposed ones the owner has not yet decided on."""
    lines = []
    if found["skipped"]:
        return _wrap(
            f"No notes apply to this run: the handoff was prepared with --without-notes, so "
            f"the notes of {found['repository']} were not read.",
            INDENT,
        )
    for item in found["active"]:
        lines += _wrap(f"{item['id']}  {item['kind']}: {item['text']}", INDENT, INDENT * 2)
    if found["proposed"]:
        count = found["proposed"]
        lines += _wrap(
            f"{count} proposed note{'' if count == 1 else 's'} not used; "
            f"{found['accept']} lists them, and accept ID adds one",
            INDENT,
        )
    return lines


def _likely(task: dict[str, Any], found: dict[str, Any]) -> str:
    if task["low_usd"] is None:
        cost = f"no history ({task['history']} of {found['min_history']} past tasks of this tier and kind in the last {found['runs_read']} runs)"
    else:
        cost = f"likely ${task['low_usd']} to ${task['high_usd']} of ${task['budget_usd']} budget, from {task['history']} past tasks in the last {found['runs_read']} runs, as of {found['as_of']}"
    chance = task.get("pass_chance")
    return cost if chance is None else f"{cost}; {round(chance * 100)}% chance of passing"


def _advice(found: dict[str, Any]) -> list[str]:
    source = found.get("advice")
    if source is not None:
        asked = source["asked_at"][:10]
        return _wrap(
            f"Chances of passing are estimates from {source['model']}, asked {asked}. They are not measured.",
            INDENT,
        )
    if found.get("advice_note"):
        return _wrap(f"No chance of passing: {found['advice_note']}.", INDENT)
    return []


def _estimate(found: dict[str, Any]) -> list[str]:
    if found["state"] == "absent":
        return _wrap(f"No estimate was made; {relay_command('estimate')} DIR records one.", INDENT)
    if found["state"] == "stale":
        lines = _wrap("The estimate describes another handoff, so it is ignored:", INDENT)
        return lines + [line for why in found["reasons"] for line in _wrap(why, INDENT * 2)]
    return [
        *(
            line
            for task in found["tasks"]
            for line in _wrap(f"task {task['id']}: {_likely(task, found)}", INDENT, INDENT * 2)
        ),
        *_advice(found),
    ]


def _sandbox(profile: str | None) -> str:
    if profile is None:
        return "not authorized"
    return f"{profile} (the name selects nothing and changes no behaviour)"


def _milestones(publication: dict[str, Any]) -> list[str]:
    found = publication["milestones"]
    if not found:
        return []
    lines = _wrap(
        "Pull requests are stacked: each milestone gets one pull request into an integration "
        "branch, and one index pull request goes from that branch into the target branch.",
        INDENT,
    )
    for item in found:
        after = f", after {', '.join(item['depends_on'])}" if item["depends_on"] else ""
        text = f"milestone {item['id']} ({item['title']}): {', '.join(item['tasks'])}{after}"
        lines += _wrap(text, INDENT * 2, INDENT * 3)
    return lines


def _listed(label: str, paths: list[str]) -> list[str]:
    if not paths:
        return []
    shown_paths = paths[:LIST_CAP]
    more = f", and {len(paths) - LIST_CAP} more" if len(paths) > LIST_CAP else ""
    return _wrap(f"{label} ({len(paths)}): {', '.join(shown_paths)}{more}", INDENT, INDENT * 2)


def _signed_in(sign_in: dict[str, Any]) -> str:
    if sign_in["state"] == "signed_in":
        return "and this shell is signed in"
    if sign_in["state"] == "access_token_expired":
        return (
            "and this shell has a login whose access token has expired; submit will refresh it, "
            "which review cannot check"
        )
    reasons = [
        *(
            [
                f"{', '.join(shown(n) for n in sign_in['missing'])} not set, in the environment "
                "or the env file"
            ]
            if sign_in["missing"]
            else []
        ),
        *(shown(item) for item in sign_in["problems"]),
    ]
    return f"but it would stop: {'; '.join(reasons)}"


def _login_command(found: dict[str, Any]) -> str:
    parts = [PROGRAM, *found["root_flags"], "login", *found["auth_dir_flags"]]
    return shlex.join([shown(part) for part in parts])


def _destination(found: dict[str, Any] | None) -> list[str]:
    if found is None:
        return _wrap("a submit from this shell: destination not determined", INDENT, INDENT * 2)
    if found["kind"] != "api":
        return _wrap(
            f"a submit from this shell goes to the local store at {shown(found['path'])}",
            INDENT,
            INDENT * 2,
        )
    text = f"a submit from this shell goes to the cloud API at {shown(found['host'])}"
    text += f" {_signed_in(found['sign_in'])}"
    if found["url_hidden"]:
        text += ". The API URL comes from this shell's settings and is not repeated here"
    lines = _wrap(text, INDENT, INDENT * 2)
    if found["sign_in"]["login_needed"]:
        lines += [f"{INDENT}sign in with:", f"{INDENT * 2}{_login_command(found)}"]
    if found["environment"]:
        names = ", ".join(shown(name) for name in found["environment"])
        lines += _wrap(
            f"the submit command needs the same environment: {names}", INDENT, INDENT * 2
        )
    return lines


def _default_wait(hours: int | None) -> list[str]:
    if hours is None:
        return []
    return _wrap(
        f"a question the owner has not answered in {_count(hours, 'hour')} takes its default "
        "answer where it has one; scope, budget and split-plan questions never do",
        INDENT,
        INDENT * 2,
    )


def _breaker_line(budget: str | None) -> list[str]:
    if budget is None:
        return []
    return _wrap(
        f"once every check passes, a model on the cheapest tier tries to break the result, up to "
        f"${budget}; the pull request lists what it tried, and what it finds never holds the "
        "pull request back",
        INDENT,
        INDENT * 2,
    )


def _pull_request(found: dict[str, Any]) -> list[str]:
    extra = []
    if found.get("source"):
        extra += _field("source", shown(found["source"]))
    if found.get("closes"):
        extra += _field("closes", ", ".join(f"#{number}" for number in found["closes"]))
    if found["title"] is None and found["description"] is None:
        return [
            *_wrap(
                "no title or description was written; the pull request names the tasks instead",
                INDENT,
                INDENT * 2,
            ),
            *extra,
        ]
    unset = "none written; the pull request names the tasks instead"
    return [
        *_field("title", shown(found["title"] or unset)),
        *_field("description", shown(found["description"] or unset)),
        *extra,
    ]


def _brief(brief: dict[str, Any]) -> str:
    words = "word count not read" if brief["words"] is None else _count(brief["words"], "word")
    return (
        f"brief {brief['path']}, {words}, {brief['bytes']} bytes, sha256 {brief['sha256_prefix']}"
    )


def _where(where: dict[str, Any]) -> list[str]:
    kind = "a checkpoint of uncommitted work" if where["checkpoint"] else "the committed tree"
    if not where["head_compared"]:
        compared = "repository not compared"
    elif where["checkpoint"]:
        compared = (
            "repository HEAD matches the commit the checkpoint was made on; "
            "working-tree changes since prepare are not detected"
        )
    else:
        compared = "repository HEAD matches the pinned commit"
    return [
        f"{INDENT}project {where['project']}, repository {where['repository']}, "
        f"target branch {where['target_branch']}",
        f"{INDENT}source {where['commit'][:12]} ({where['commit']}), {kind}",
        f"{INDENT}{compared}",
        f"{INDENT}bundle hash {where['content_sha256']}",
        *_wrap(_brief(where["brief"]), INDENT, INDENT * 2),
        *_listed("captured from uncommitted work", where["captured"]),
        *_listed("left out, untracked or excluded", where["left_out"]),
        *_destination(where["destination"]),
    ]


def _questions(found: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if found["decisions"]:
        lines += ["", "OPEN DECISIONS", f"{INDENT}each one blocks submit"]
        for item in found["decisions"]:
            lines += _wrap(f"decision {item['id']}: {item['summary']}", INDENT, INDENT * 2)
    if found["problems"]:
        lines += ["", "PROBLEMS"]
        for item in found["problems"]:
            lines += _wrap(item, INDENT, INDENT * 2)
    if found["warnings"]:
        lines += ["", "WARNINGS"]
        for item in found["warnings"]:
            lines += _wrap(item, INDENT, INDENT * 2)
    return lines or ["", f"{INDENT}no open decisions, problems or warnings"]


def _section(title: str, body: list[str]) -> list[str]:
    return ["", title, *body]


def _choices(chosen: dict[str, int] | None) -> str:
    if chosen is None:
        return "unknown, no scoping record"
    return (
        f"{chosen['owner']} by owner, {chosen['default']} by default, {chosen['advice']} by advice"
    )


SENT = "this handoff's brief and its tasks' goals and writable paths"


def _sent(sent: bool | None) -> list[str]:
    """What leaves for the classification service on submit, nothing when nothing does."""
    if sent is False:
        return []
    if sent:
        text = f"{SENT} are sent to the classification service when you submit"
    else:
        text = (
            f"{SENT} may be sent to the classification service, depending on the install's settings"
        )
    return _wrap(text, INDENT, INDENT * 2)


def _agreeing(
    agree: dict[str, Any],
    publication: dict[str, Any],
    proof: dict[str, Any],
    moves: list[str],
    command: str,
) -> list[str]:
    sentence = _publish(publication)
    if agree["publication"] == AUTO_MERGE:
        sentence += f" {AUTO_MERGE} does not merge."
    return [
        f"{INDENT}{_count(agree['tasks'], 'task')}",
        f"{INDENT}tiers: {', '.join(agree['tiers'])}",
        f"{INDENT}tiers chosen: {_choices(agree['tiers_chosen_by'])}",
        f"{INDENT}ceiling ${agree['gross_ceiling_usd']}",
        *moves,
        *_wrap(f"publication: {sentence}", INDENT, INDENT * 2),
        *_field("sandbox deployment", _sandbox(agree["sandbox_deployment"])),
        *_sent(agree["sent_to_service"]),
        f"{INDENT}{_count(agree['milestones'], 'milestone')}",
        f"{INDENT}{_count(agree['weak_or_unproven_tasks'], 'weak or unproven task')}",
        *(
            [f"{INDENT}the ceiling is over the approval line; submit needs --approve-ceiling"]
            if "approve_ceiling" in agree["settle"]
            else []
        ),
        *(
            [f"{INDENT}the proof did not prove this handoff; submit needs --allow-unproven"]
            if proof["proven"] is False
            else []
        ),
        *(
            [f"{INDENT}publishing here is not allowed yet; submit needs --publish-later"]
            if "publish_later" in agree["settle"]
            else []
        ),
        "",
        f"{INDENT}{command}",
    ]


def _prepare(directory: str, repo: str | None) -> str:
    where = shlex.quote(shown(repo)) if repo else "REPO"
    return f"{relay_command('prepare')} {shlex.quote(directory)} --repo {where}"


def _not_current(data: dict[str, Any], directory: str) -> str:
    lines = [f"not current: {reason}" for reason in data["reasons"]]
    out = [line for text in lines for line in _wrap(text)]
    if data["open_decisions"]:
        out += ["", "OPEN DECISIONS", f"{INDENT}each one blocks submit"]
        for item in data["open_decisions"]:
            out += _wrap(f"decision {item['id']}: {item['summary']}", INDENT, INDENT * 2)
    if data["prepare_problems"]:
        out += ["", "PROBLEMS"]
        for item in data["prepare_problems"]:
            out += _wrap(f"prepare reported: {item}", INDENT, INDENT * 2)
    out += ["", f"run {_prepare(directory, data['repo'])} and review again"]
    return "\n".join(out) + "\n"


def _as_typed(data: dict[str, Any], directory: str) -> bool:
    """Whether every path and flag value the screen prints is what the command needs."""
    found = (data.get("where") or {}).get("destination") or {}
    values = [data["directory"], *found.get("root_flags", []), *found.get("flags", [])]
    return directory == data["directory"] and all(shown(item) == item for item in values)


def render(data: dict[str, Any]) -> str:
    """The screen, or the reasons there is none."""
    directory = shown(data["directory"])
    note = [] if _as_typed(data, directory) else [HAND_TYPED]
    if data["status"] == "not_current":
        return _not_current(data, directory).rstrip("\n") + "\n" + "".join(f"{x}\n" for x in note)
    pub = data["publication"]
    sentence = _wrap(_publish(pub), INDENT)
    lines = [f"REVIEW  {directory}", *note]
    lines += _section("PULL REQUEST", _pull_request(data["pull_request"]))
    lines += _section("WHAT AND WHERE", _where(data["where"]))
    steps = [shown(step) for step in data["prove_steps"]]
    prepare = _prepare(directory, data["repo"])
    proof = [*_proof(data["proof"], steps, prepare), *_authoring(data.get("authoring"))]
    lines += _section("PROOF", proof)
    lines += _section("REQUIREMENTS", _vetting(data["vetting"], directory))
    if data["vetting"]["statements"]:
        lines += _section("STATEMENTS", _statements(data["vetting"]))
    lines += _section("TASKS", [x for task in data["tasks"] for x in [*_task(task), ""]][:-1])
    if data["carry"]["state"] != "absent":
        lines += _section("CARRY", _carry(data["carry"]))
    if data["notes"]["present"]:
        lines += _section("NOTES", _notes(data["notes"]))
    moves = _escalation(data["money"], data["tasks"], data["carry"])
    lines += _section("MONEY", _money(data["money"], data["carry"], moves))
    lines += _section(
        "PUBLICATION",
        [
            *sentence,
            *_field("sandbox deployment", _sandbox(pub["sandbox_deployment"])),
            *_milestones(pub),
            f"{INDENT}deadline {_count(pub['deadline_hours'], 'hour')}, one attempt at most "
            f"{_count(pub['max_attempt_hours'], 'hour')}",
            *_default_wait(pub["answer_default_hours"]),
            *_breaker_line(pub["breaker_budget_usd"]),
        ],
    )
    lines += _questions(data["open"])
    if data["advice"]:
        lines += _section("ADVICE", _wrap(data["advice"].capitalize() + ".", INDENT))
    flags = shlex.join([shown(item) for item in data["agreeing"]["submit_flags"]])
    root = data["where"]["destination"] or {}
    first = shlex.join([PROGRAM, *(shown(item) for item in root.get("root_flags", []))])
    command = f"{first} submit {shlex.quote(directory)}" + (f" {flags}" if flags else "")
    lines += _section(
        "YOU ARE AGREEING TO", _agreeing(data["agreeing"], pub, data["proof"], moves, command)
    )
    return "\n".join(lines) + "\n"

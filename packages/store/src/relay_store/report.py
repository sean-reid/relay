"""A run as its owner reads it, built only from what the store holds."""

import shlex
from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from relay_domain.commandline import from_checkout
from relay_domain.conventional import prose
from relay_domain.escalation import FINISHED, EscalatedTask, pool_standing
from relay_domain.events import EntityKind, Event
from relay_domain.manifest import Escalation, RunManifest, Task
from relay_domain.money import ceil_nanos, format_usd, from_nanos, to_nanos
from relay_domain.review import ReviewFinding, finding_text
from relay_domain.splitting import SplitPlan
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord, attempt_route_policy
from relay_store import report_advice, report_breaker, report_held_out
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.evidence import (
    FAILED,
    PROVISIONAL_DETAIL,
    UNAVAILABLE,
    EvidenceStore,
    Found,
    names,
    reading,
)
from relay_store.evidence_digest import DigestedEvidence, Seen
from relay_store.inputs import Inputs
from relay_store.metering import EVIDENCE_COUNTS, EVIDENCE_TEXT, fields_of
from relay_store.plans import every_task, plans_of
from relay_store.records import Records

OWNER_ZONE = ZoneInfo("America/Los_Angeles")


class Reading(NamedTuple):
    """What the report takes from one attempt's evidence: the cells it shows, and what the
    controller reads as the attempt's cost."""

    shown: dict[str, Any]
    spent: int | None


Readings = dict[tuple[str, str], Reading]


def build(
    records: Records,
    inputs: Inputs,
    evidence: EvidenceStore,
    run_id: str,
    digested: DigestedEvidence | None = None,
    *,
    brief: bool = False,
    memo: report_held_out.Memo | None = None,
) -> dict[str, Any]:
    """The run record, its tasks and attempts, its candidate, inputs, and history, as data.

    With `digested`, the run's evidence is read through its digests. With `brief`, the routing
    advice, the breaker record and the input index, which a caller that does not show them need
    not read, are left out, and the acceptance manifest is read only for a run that has checks
    to show. A run the breaker did not try has no `breaker` key.
    """
    run = records.run(run_id)
    manifest = inputs.manifest(run.input_revision)
    held = {record.task_id: record for record in records.tasks(run.run_id)}
    candidate = records.candidate(run.run_id)
    readings = evidence_readings(evidence, run.run_id, digested)
    metered = {key: reading.shown for key, reading in readings.items()}
    tried = None if brief else report_breaker.view(records, run.run_id)
    plans = plans_of(manifest, records, run.run_id)
    every = every_task(manifest, plans)
    attempts = records.attempts_by_task(run.run_id, [task.id for task in every])
    events = records.events(run.run_id)
    checked = (
        bool(candidate and candidate.checks)
        or any(record.carried for record in held.values())
        or any(attempt.checks for found in attempts.values() for attempt in found)
    )
    withheld = (
        report_held_out.read(inputs, run, manifest, memo)
        if checked or not brief
        else report_held_out.Withheld(None, None)
    )
    escalation = manifest.execution.escalation
    pooled = (
        None
        if escalation is None
        else _pool(manifest, every, escalation, attempts, held, readings, metered)
    )
    return {
        "run": run.model_dump(mode="json"),
        **({} if pooled is None else {"escalation": pooled["run"]}),
        "tasks": [
            {
                "id": task.id,
                "kind": task.kind.value,
                "depends_on": list(task.depends_on),
                "environment": task.environment,
                "route_policy": task.route_policy,
                "model_budget_usd": str(task.model_budget_usd),
                "checks": list(task.acceptance_checks),
                **({"change": True} if task.change else {}),
                "record": withheld.task(held.get(task.id)),
                **_plan_of(task, plans),
                **({} if pooled is None else {"escalation": pooled["tasks"][task.id]}),
                "attempts": [
                    {
                        **withheld.attempt(attempt),
                        "route_policy": attempt_route_policy(attempt, task.route_policy),
                        "evidence": metered.get((attempt.task_id, attempt.attempt_id)),
                    }
                    for attempt in attempts[task.id]
                ],
            }
            for task in every
        ],
        "candidate": withheld.candidate(candidate),
        **({} if brief else {"advice": report_advice.view(records, run.run_id)}),
        **({} if brief or tried is None else {"breaker": tried}),
        "pull_request": pull_request(events),
        **({} if brief else {"inputs": withheld.inputs(inputs.index(run.input_revision))}),
        "events": [event.model_dump(mode="json") for event in events],
    }


def _plan_of(task: Task, plans: dict[str, SplitPlan]) -> dict[str, Any]:
    plan = plans.get(task.id)
    if plan is None:
        return {}
    return {
        "plan": {
            "summary": plan.summary,
            "tasks": [plan.task_id(sub) for sub in plan.tasks],
            "budget_usd": None if plan.budget_usd is None else format_usd(plan.budget_usd),
        }
    }


def _settled(attempt: AttemptRecord, metered: dict[tuple[str, str], dict[str, Any]]) -> int:
    """The attempt's settled cost in nanodollars, rounded as the run summary rounds it."""
    cost = (metered.get((attempt.task_id, attempt.attempt_id)) or {}).get("ledger_usd")
    return ceil_nanos(Decimal(cost)) if cost else 0


def spent_of(data: dict[str, Any], run_id: str) -> int | None:
    """What an attempt's final evidence says it cost, settled and held funds together, as the
    controller reads it; None when the evidence is another attempt's, provisional or damaged."""
    if not names(data, run_id, str(data.get("task_id")), str(data.get("attempt_id"))):
        return None
    if data.get("detail") == PROVISIONAL_DETAIL:
        return None
    settled, held = data.get("ledger_nanos"), data.get("held_nanos", 0)
    if any(
        not isinstance(each, int) or isinstance(each, bool) or each < 0 for each in (settled, held)
    ):
        return None
    return int(settled) + int(held)  # type: ignore[arg-type]


def _spent(readings: Readings, attempt: AttemptRecord) -> int | None:
    found = readings.get((attempt.task_id, attempt.attempt_id))
    return None if found is None else found.spent


def _pool(
    manifest: RunManifest,
    every: tuple[Task, ...],
    block: Escalation,
    attempts: dict[str, tuple[AttemptRecord, ...]],
    held: dict[str, TaskRecord],
    readings: Readings,
    metered: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """The escalation settings and the pool, and each task's escalation.

    The pool's committed and free figures come from `pool_standing`, the function the controller
    checks before it escalates a task. A task's spend before and after escalation is settled spend
    only, split by the `rung` its attempt record carries, whatever its evidence says.
    """
    tasks: dict[str, dict[str, Any]] = {}
    escalated: list[EscalatedTask] = []
    for task in every:
        mine = attempts[task.id]
        record = held.get(task.id)
        above = [attempt for attempt in mine if attempt.rung]
        spent = [0, 0]
        for attempt in mine:
            spent[1 if attempt.rung else 0] += _settled(attempt, metered)
        first = min((attempt.number for attempt in above), default=None)
        moved = bool(above) or bool(record and record.rung)
        tasks[task.id] = {
            "rung": record.rung if record else 0,
            "escalated": moved,
            "escalated_on_attempt": first,
            "rung_0_usd": format_usd(from_nanos(spent[0])),
            "rung_1_usd": format_usd(from_nanos(spent[1])),
        }
        if moved:
            done = bool(record and record.state in FINISHED)
            costs = [_spent(readings, attempt) for attempt in above] if done else []
            total = (
                None if any(each is None for each in costs) else sum(each or 0 for each in costs)
            )
            escalated.append(EscalatedTask(done, total))
    pool = manifest.budget.escalation_model_usd or Decimal(0)
    standing = pool_standing(to_nanos(pool), to_nanos(block.task_budget_usd), escalated)
    committed, free = standing.committed_nanos, standing.free_nanos
    return {
        "run": {
            "to": block.to,
            "task_budget_usd": format_usd(block.task_budget_usd),
            "max_attempts": block.max_attempts,
            "pool_usd": format_usd(pool),
            "committed_usd": None if committed is None else format_usd(from_nanos(committed)),
            "free_usd": None if free is None else format_usd(from_nanos(free)),
            "over_committed": standing.over_committed,
            "can_escalate": standing.can_escalate,
        },
        "tasks": tasks,
    }


def evidence_data(evidence: EvidenceStore, run_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    """Each attempt's evidence object as stored, keyed by the task and attempt ids inside it."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    with reading(evidence.read_all(run_id)) as items:
        for item in items:
            data = item.data
            if data is None:
                if item.reason == UNAVAILABLE:
                    raise StoreUnavailableError("some of the run's evidence could not be read")
                if item.reason == FAILED:
                    raise StoreError("some of the run's evidence could not be read")
                continue
            task, attempt = data.get("task_id"), data.get("attempt_id")
            if isinstance(task, str) and isinstance(attempt, str):
                found[task, attempt] = data
    return found


def evidence_readings(
    evidence: EvidenceStore, run_id: str, digested: DigestedEvidence | None = None
) -> Readings:
    """A reading of each attempt's evidence, keyed by the task and attempt ids inside it."""
    if digested is None:
        return {
            key: Reading(fields_of(data), spent_of(data, run_id))
            for key, data in evidence_data(evidence, run_id).items()
        }
    found: Readings = {}
    with reading(digested.read(run_id)) as items:
        for item in _usable(items):
            if isinstance(item, Seen):
                found[item.task_id, item.attempt_id] = Reading(
                    item.meter.shown.model_dump(), item.meter.spent
                )
            else:
                data = item.data or {}
                task, attempt = data.get("task_id"), data.get("attempt_id")
                if isinstance(task, str) and isinstance(attempt, str):
                    found[task, attempt] = Reading(fields_of(data), spent_of(data, run_id))
    return found


def _usable(items: Iterable[Found | Seen]) -> Iterable[Found | Seen]:
    """`items` that hold evidence; one that could not be read raises, one that is damaged is left out."""
    for item in items:
        if isinstance(item, Found) and item.data is None:
            if item.reason == UNAVAILABLE:
                raise StoreUnavailableError("some of the run's evidence could not be read")
            if item.reason == FAILED:
                raise StoreError("some of the run's evidence could not be read")
            continue
        yield item


def attempt_evidence(evidence: EvidenceStore, run_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    """What each attempt's evidence file says, keyed by the task and attempt ids inside it.

    A file that cannot be read, or a field of the wrong type, leaves that attempt's cells empty
    and nothing else.
    """
    return {key: fields_of(data) for key, data in evidence_data(evidence, run_id).items()}


def pull_request(events: tuple[Event, ...]) -> str | None:
    """The pull request URL the run's move to completed_with_pr cites."""
    for event in reversed(events):
        if event.entity is EntityKind.RUN and event.new_state == RunState.COMPLETED_WITH_PR:
            return event.evidence[0] if event.evidence else None
    return None


def _state(task: dict[str, Any]) -> str:
    return task["record"]["state"] if task["record"] else "not started"


def _reviews(attempts: list[dict[str, Any]]) -> list[str]:
    """One line for each review that reached a verdict, then one for each finding it made."""
    lines: list[str] = []
    for attempt in attempts:
        review = attempt.get("review")
        found = review.get("verdict") if review else None
        if review is None or not found:
            continue
        who = f" by {review['reviewer_model']}" if review.get("reviewer_model") else ""
        said = "approved" if found["verdict"] == "approve" else "did not pass"
        lines.append(f"    review of {review['subject']}{who}: {said}")
        lines += [
            f"      {_line(finding_text(ReviewFinding.model_validate(item)))}"
            for item in found["findings"]
        ]
    return lines


def _checks(checks: list[dict[str, Any]]) -> str:
    return ", ".join(f"{check['check_id']}{_held(check)} {check['outcome']}" for check in checks)


def _held(check: dict[str, Any]) -> str:
    return " (held out)" if check.get("held_out") else ""


def _line(text: str) -> str:
    return " ".join(text.split())


def _cell(text: str) -> str:
    return _line(text).replace("|", "\\|")


def _local(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(OWNER_ZONE).strftime("%Y-%m-%d %H:%M %Z")


def _cents(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _next_step(report: dict[str, Any], local: bool, store: str | None) -> str:
    """What the owner does now. `local` says the run is in a file store on this machine."""
    run = report["run"]
    state, run_id = RunState(run["state"]), run["run_id"]
    where = "" if store is None else f" --store {shlex.quote(store)}"
    carry = f"{from_checkout('run')} {run_id} --month-limit-usd AMOUNT{where}"
    if state is RunState.QUEUED and local:
        return carry
    if state in (RunState.RUNNING, RunState.VERIFYING) and local:
        return f"wait, or if no worker is running: {carry}"
    if state is RunState.PUBLISHING:
        asked = report.get("publish_request")
        if asked and asked["problem"] is None and asked["run_version"] == run["version"]:
            return "wait"
        return f"{from_checkout('publish')} {run_id}{' --as owner' if local else ''}{where}"
    if state is RunState.PAUSED:
        return f"{from_checkout('resume')} {run_id}{where}"
    if state is RunState.NEEDS_INPUT:
        return f"{from_checkout('questions')} {run_id}{where}"
    if state is RunState.COMPLETED_WITH_PR:
        return "review the pull request"
    if state is RunState.MERGED:
        return "nothing, it is merged"
    if state in (RunState.INCOMPLETE, RunState.FAILED, RunState.CANCELLED):
        return f"{from_checkout('report')} {run_id}{where}"
    return "wait"


def _headline(report: dict[str, Any], local: bool, store: str | None) -> str:
    tasks = report["tasks"]
    done = sum(_state(task) == TaskState.ACCEPTED for task in tasks)
    costs = [
        (attempt["evidence"] or {}).get("ledger_usd")
        for task in tasks
        for attempt in task["attempts"]
    ]
    costs.append((report.get("breaker") or {}).get("spent_usd"))
    spent = sum((Decimal(cost) for cost in costs if cost), Decimal(0))
    noun = "task" if len(tasks) == 1 else "tasks"
    return (
        f"{done} of {len(tasks)} {noun} done, ${_cents(spent)} of "
        f"${report['run']['budget_total_usd']}, next: {_next_step(report, local, store)}"
    )


def status(report: dict[str, Any], *, local: bool = False, store: str | None = None) -> str:
    """The short form, under one line that says how far along the run is and what comes next."""
    run = report["run"]
    lines = [
        _headline(report, local, store),
        f"run        {run['run_id']}",
        f"state      {run['state']} (version {run['version']})",
        f"project    {run['project_id']} on {run['repository']}, target {run['target_branch']}",
        f"source     {run['source_commit']}",
        f"inputs     {run['input_revision']}",
        f"budget     ${run['budget_total_usd']}",
        f"submitted  {_local(run['submitted_at'])}",
        f"deadline   {_local(run['deadline_at'])}",
        "tasks",
    ]
    for task in report["tasks"]:
        after = f"  after {', '.join(task['depends_on'])}" if task["depends_on"] else ""
        tries = f"  {len(task['attempts'])} attempts" if task["attempts"] else ""
        lines.append(f"  {task['id']}  {_state(task)}{tries}{after}")
        if task.get("plan"):
            joined = (task["record"] or {}).get("joined_by")
            ended = f", joined by {joined}" if joined else ""
            lines.append(
                f"    split into {', '.join(task['plan']['tasks'])}{ended}: "
                f"{_line(task['plan']['summary'])}"
            )
        if task.get("change"):
            lines.append("    change: reviewed on acceptance")
        lines += _reviews(task["attempts"])
        if task["record"] and task["record"].get("reopened"):
            lines.append(f"    run again: {_line(task['record']['reopened'])}")
        if any(attempt.get("satisfied_earlier") for attempt in task["attempts"]):
            lines.append("    satisfied by earlier work; its commit adds no change")
        if task["record"] and task["record"]["blocker"]:
            lines.append(f"    {_line(task['record']['blocker'])}")
    candidate = report["candidate"]
    if candidate:
        lines.append(f"change     {_candidate_head(candidate)}")
    if report["pull_request"]:
        lines.append(f"pull request  {report['pull_request']}")
    return "\n".join(lines) + "\n"


def render(report: dict[str, Any]) -> str:
    """The report as markdown."""
    run = report["run"]
    inputs = report["inputs"]
    shown = f"{run['state']} (version {run['version']})"
    lines = [
        f"# Run {run['run_id']}",
        "",
        f"- State: {shown}",
        f"- Project `{run['project_id']}` on `{run['repository']}`, "
        f"target `{run['target_branch']}`",
        f"- Source commit `{run['source_commit']}`",
        f"- Input revision `{run['input_revision']}`",
        f"- Manifest sha256 `{run['manifest_sha256']}`",
        f"- Gross ceiling ${run['budget_total_usd']}",
        f"- Submitted {_local(run['submitted_at'])}",
        f"- Deadline {_local(run['deadline_at'])}",
        *_pool_lines(report.get("escalation")),
        *([f"- Pull request {report['pull_request']}"] if report["pull_request"] else []),
        "",
        *_task_lines(report["tasks"], report.get("escalation")),
        "",
        *_attempt_lines(report["tasks"]),
        *_candidate_lines(report["candidate"]),
        *report_breaker.lines(report.get("breaker")),
        *(report_advice.lines(report["advice"], _local) if "advice" in report else []),
        *report_held_out.input_lines(inputs),
        "## History",
        "",
        "| When | Actor | From | To | Why |",
        "| --- | --- | --- | --- | --- |",
        *(
            f"| {_local(event['at'])} | {_cell(event['actor']['kind'])} {_cell(event['actor']['id'])} "
            f"| {event['prior_state']} | {event['new_state']} | {_cell(event['rationale'])} |"
            for event in report["events"]
        ),
        "",
    ]
    return "\n".join(lines)


def _pool_lines(pool: dict[str, Any] | None) -> list[str]:
    if pool is None:
        return []
    needs = f"Another escalation needs ${pool['task_budget_usd']}."
    if pool["committed_usd"] is None:
        held = "what it has committed cannot be read."
    else:
        over = ", over the pool" if pool["over_committed"] else ""
        held = f"${pool['committed_usd']} committed{over}, ${pool['free_usd']} free."
    return [
        f"- Escalation to `{pool['to']}`: up to {pool['max_attempts']} attempts, "
        f"${pool['task_budget_usd']} a task",
        f"- Escalation pool ${pool['pool_usd']}: {held} {needs}",
    ]


def _escalated(found: dict[str, Any], to: str) -> str:
    if not found["escalated"]:
        return "no"
    on = found["escalated_on_attempt"]
    return f"moved to {to}, not run yet" if on is None else f"first ran on {to} as attempt {on}"


def _task_lines(tasks: list[dict[str, Any]], pool: dict[str, Any] | None) -> list[str]:
    heads = [
        "Task",
        "State",
        "Kind",
        "Depends on",
        "Environment",
        "Route policy",
        "Model budget",
        "Checks",
    ]
    if pool is not None:
        heads += ["Escalated", "Spent before escalation", "Spent after escalation"]
    rows = []
    for task in tasks:
        cells = [
            task["id"],
            _state(task),
            task["kind"],
            ", ".join(task["depends_on"]),
            task["environment"],
            task["route_policy"],
            f"${task['model_budget_usd']}",
            ", ".join(task["checks"]),
        ]
        if pool is not None and "escalation" in task:
            found = task["escalation"]
            cells += [
                _escalated(found, pool["to"]),
                f"${found['rung_0_usd']}",
                f"${found['rung_1_usd']}",
            ]
        elif pool is not None:
            cells += [""] * 3
        rows.append(f"| {' | '.join(cells)} |")
    return [
        "## Tasks",
        "",
        f"| {' | '.join(heads)} |",
        f"|{' --- |' * len(heads)}",
        *rows,
        *(
            f"- Task `{task['id']}` was reopened at start: {prose(task['record']['reopened'])}"
            for task in tasks
            if task["record"] and task["record"].get("reopened")
        ),
    ]


def _attempt_lines(tasks: list[dict[str, Any]]) -> list[str]:
    attempts = [attempt for task in tasks for attempt in task["attempts"]]
    if not attempts:
        return []
    metered = any(attempt["evidence"] for attempt in attempts)
    heads = ["Attempt", "State", "Base", "Candidate", "Checks", "Why"]
    escalated = any(attempt["rung"] for attempt in attempts)
    if escalated:
        heads += ["Route policy"]
    if metered:
        heads += [
            "Model",
            "Effort",
            "Turns",
            "Requests",
            "Input tokens",
            "Output tokens",
            "Cost",
            "Subject replaced",
        ]
    return [
        "## Attempts",
        "",
        f"| {' | '.join(heads)} |",
        f"|{' --- |' * len(heads)}",
        *(
            f"| {attempt['attempt_id']} | {attempt['state']}{_earlier(attempt)} "
            f"| `{attempt['base_commit']}` "
            f"| {_commit(attempt['result'] and attempt['result']['candidate_commit'])} "
            f"| {_cell(_checks(attempt['checks']))} | {_cell(attempt['detail'])} |"
            + (f" {attempt['route_policy']} |" if escalated else "")
            + (_metered(attempt["evidence"]) if metered else "")
            for attempt in attempts
        ),
        "",
    ]


def _earlier(attempt: dict[str, Any]) -> str:
    return " (satisfied by earlier work, no change)" if attempt.get("satisfied_earlier") else ""


def _metered(evidence: dict[str, Any] | None) -> str:
    found = evidence or {}
    cost = found.get("ledger_usd")
    shown = [found.get(name) for name in (*EVIDENCE_TEXT, *EVIDENCE_COUNTS)]
    cells = [_cell(str(value)) if value is not None else "" for value in shown]
    cells.append(f"${cost}" if cost else "")
    cells.append("yes" if found.get("subject_replaced") else "")
    return "".join(f" {text} |" for text in cells)


def _commit(commit: str | None) -> str:
    return f"`{commit}`" if commit else ""


def _candidate_head(candidate: dict[str, Any]) -> str:
    if candidate["head"] != candidate["base_commit"]:
        return str(candidate["head"])
    return "no change from the source" if candidate["integrated"] else "nothing added yet"


def _candidate_lines(candidate: dict[str, Any] | None) -> list[str]:
    if candidate is None:
        return []
    head, base = candidate["head"], candidate["base_commit"]
    if head != base:
        placed = f"- Head `{head}` on top of `{base}`"
    elif candidate["integrated"]:
        placed = (
            f"- The integrated work changed nothing; the head is still the source commit `{base}`"
        )
    else:
        placed = f"- Nothing has been integrated yet; the source commit is `{base}`"
    return [
        "## Candidate",
        "",
        placed,
        *(
            f"- Integrated {step['task_id']} from `{step['candidate_commit']}`, "
            f"giving `{step['head']}`"
            for step in candidate["integrated"]
        ),
        *(
            f"- Combined check {check['check_id']}{_held(check)}: {check['outcome']}"
            + (f" ({_line(check['detail'])})" if check["detail"] else "")
            for check in candidate["checks"]
        ),
        "",
    ]

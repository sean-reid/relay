"""A run as its owner reads it, built only from what the store holds."""

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from relay_domain.base import Contract
from relay_domain.events import EntityKind, Event
from relay_domain.loading import load_json
from relay_domain.states import RunState
from relay_store.local import LocalStore

OWNER_ZONE = ZoneInfo("America/Los_Angeles")
EVIDENCE_DIRECTORY = "evidence"
MAX_EVIDENCE_BYTES = 1 << 20
EVIDENCE_COUNTS = ("turns", "requests", "input_tokens", "output_tokens")
EVIDENCE_TEXT = ("model", "effort")
USD = re.compile(r"\d{1,15}\.\d{2,12}")


def build(store: LocalStore, reference: str) -> dict[str, Any]:
    """The run record, its tasks and attempts, its candidate, inputs, and history, as data."""
    run = store.run(reference)
    manifest = store.manifest(run.input_revision)
    records = {record.task_id: record for record in store.tasks(run.run_id)}
    candidate = store.candidate(run.run_id)
    evidence = _evidence(store.run_directory(run.run_id) / EVIDENCE_DIRECTORY)
    return {
        "run": run.model_dump(mode="json"),
        "tasks": [
            {
                "id": task.id,
                "kind": task.kind.value,
                "depends_on": list(task.depends_on),
                "environment": task.environment,
                "route_policy": task.route_policy,
                "model_budget_usd": str(task.model_budget_usd),
                "checks": list(task.acceptance_checks),
                "record": _dump(records.get(task.id)),
                "attempts": [
                    {
                        **attempt.model_dump(mode="json"),
                        "evidence": evidence.get((attempt.task_id, attempt.attempt_id)),
                    }
                    for attempt in store.attempts(run.run_id, task.id)
                ],
            }
            for task in manifest.tasks
        ],
        "candidate": _dump(candidate),
        "pull_request": pull_request(store.events(run.run_id)),
        "inputs": store.index(run.input_revision).model_dump(mode="json"),
        "events": [event.model_dump(mode="json") for event in store.events(run.run_id)],
    }


def _evidence(directory: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """What each attempt's evidence file says, keyed by the task and attempt ids inside it.

    The files are data a crash or a person may have damaged: one that cannot be read, or a
    field of the wrong type, leaves that attempt's cells empty and nothing else.
    """
    found: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        paths = sorted(directory.rglob("*.json"))
    except OSError:
        return found
    for path in paths:
        data = _read(path)
        if data is None:
            continue
        task, attempt = data.get("task_id"), data.get("attempt_id")
        if isinstance(task, str) and isinstance(attempt, str):
            found[task, attempt] = _fields(data)
    return found


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_EVIDENCE_BYTES:
            return None
        data = load_json(path.read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _fields(data: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for name in EVIDENCE_TEXT:
        value = data.get(name)
        fields[name] = value if isinstance(value, str) else None
    for name in EVIDENCE_COUNTS:
        value = data.get(name)
        counted = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        fields[name] = value if counted else None
    cost = data.get("ledger_usd")
    fields["ledger_usd"] = cost if isinstance(cost, str) and USD.fullmatch(cost) else None
    return fields


def pull_request(events: tuple[Event, ...]) -> str | None:
    """The pull request URL the run's move to completed_with_pr cites."""
    for event in reversed(events):
        if event.entity is EntityKind.RUN and event.new_state == RunState.COMPLETED_WITH_PR:
            return event.evidence[0] if event.evidence else None
    return None


def _dump(record: Contract | None) -> dict[str, Any] | None:
    return None if record is None else record.model_dump(mode="json")


def _state(task: dict[str, Any]) -> str:
    return task["record"]["state"] if task["record"] else "not started"


def _checks(checks: list[dict[str, Any]]) -> str:
    return ", ".join(f"{check['check_id']} {check['outcome']}" for check in checks)


def _line(text: str) -> str:
    return " ".join(text.split())


def _cell(text: str) -> str:
    return _line(text).replace("|", "\\|")


def _local(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(OWNER_ZONE).strftime("%Y-%m-%d %H:%M %Z")


def status(report: dict[str, Any]) -> str:
    run = report["run"]
    lines = [
        f"run        {run['run_id']}",
        f"state      {run['state']} (version {run['version']})",
        f"project    {run['project_id']} on {run['repository']}, target {run['target_branch']}",
        f"source     {run['source_commit']}",
        f"inputs     {run['input_revision']}",
        f"ceiling    ${run['budget_total_usd']}",
        f"submitted  {_local(run['submitted_at'])}",
        f"deadline   {_local(run['deadline_at'])}",
        "tasks",
    ]
    for task in report["tasks"]:
        after = f"  after {', '.join(task['depends_on'])}" if task["depends_on"] else ""
        tries = f"  {len(task['attempts'])} attempts" if task["attempts"] else ""
        lines.append(f"  {task['id']}  {_state(task)}{tries}{after}")
        if task["record"] and task["record"]["blocker"]:
            lines.append(f"    {_line(task['record']['blocker'])}")
    if report["candidate"]:
        lines.append(f"candidate  {report['candidate']['head']}")
    if report["pull_request"]:
        lines.append(f"pull request  {report['pull_request']}")
    return "\n".join(lines) + "\n"


def render(report: dict[str, Any]) -> str:
    run = report["run"]
    inputs = report["inputs"]
    lines = [
        f"# Run {run['run_id']}",
        "",
        f"- State: {run['state']} (version {run['version']})",
        f"- Project `{run['project_id']}` on `{run['repository']}`, "
        f"target `{run['target_branch']}`",
        f"- Source commit `{run['source_commit']}`",
        f"- Input revision `{run['input_revision']}`",
        f"- Manifest sha256 `{run['manifest_sha256']}`",
        f"- Gross ceiling ${run['budget_total_usd']}",
        f"- Submitted {_local(run['submitted_at'])}",
        f"- Deadline {_local(run['deadline_at'])}",
        *([f"- Pull request {report['pull_request']}"] if report["pull_request"] else []),
        "",
        "## Tasks",
        "",
        "| Task | State | Kind | Depends on | Environment | Route policy | Model budget | Checks |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *(
            f"| {task['id']} | {_state(task)} | {task['kind']} | {', '.join(task['depends_on'])} "
            f"| {task['environment']} | {task['route_policy']} | ${task['model_budget_usd']} "
            f"| {', '.join(task['checks'])} |"
            for task in report["tasks"]
        ),
        "",
        *_attempt_lines(report["tasks"]),
        *_candidate_lines(report["candidate"]),
        "## Inputs",
        "",
        "| File | Bytes | sha256 |",
        "| --- | --- | --- |",
        *(
            f"| `{file['path']}` | {file['size']} | `{file['sha256']}` |"
            for file in inputs["files"]
        ),
        "",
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


def _attempt_lines(tasks: list[dict[str, Any]]) -> list[str]:
    attempts = [attempt for task in tasks for attempt in task["attempts"]]
    if not attempts:
        return []
    metered = any(attempt["evidence"] for attempt in attempts)
    heads = ["Attempt", "State", "Base", "Candidate", "Checks", "Why"]
    if metered:
        heads += ["Model", "Effort", "Turns", "Requests", "Input tokens", "Output tokens", "Cost"]
    return [
        "## Attempts",
        "",
        f"| {' | '.join(heads)} |",
        f"|{' --- |' * len(heads)}",
        *(
            f"| {attempt['attempt_id']} | {attempt['state']} | `{attempt['base_commit']}` "
            f"| {_commit(attempt['result'] and attempt['result']['candidate_commit'])} "
            f"| {_cell(_checks(attempt['checks']))} | {_cell(attempt['detail'])} |"
            + (_metered(attempt["evidence"]) if metered else "")
            for attempt in attempts
        ),
        "",
    ]


def _metered(evidence: dict[str, Any] | None) -> str:
    found = evidence or {}
    cost = found.get("ledger_usd")
    shown = [found.get(name) for name in (*EVIDENCE_TEXT, *EVIDENCE_COUNTS)]
    cells = [_cell(str(value)) if value is not None else "" for value in shown]
    cells.append(f"${cost}" if cost else "")
    return "".join(f" {cell} |" for cell in cells)


def _commit(commit: str | None) -> str:
    return f"`{commit}`" if commit else ""


def _candidate_lines(candidate: dict[str, Any] | None) -> list[str]:
    if candidate is None:
        return []
    return [
        "## Candidate",
        "",
        f"- Head `{candidate['head']}` on top of `{candidate['base_commit']}`",
        *(
            f"- Integrated {step['task_id']} from `{step['candidate_commit']}`, "
            f"giving `{step['head']}`"
            for step in candidate["integrated"]
        ),
        *(
            f"- Combined check {check['check_id']}: {check['outcome']}"
            + (f" ({_line(check['detail'])})" if check["detail"] else "")
            for check in candidate["checks"]
        ),
        "",
    ]

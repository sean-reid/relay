"""The title and body of a run's pull request."""

from collections.abc import Sequence
from typing import Any

from relay_domain.conventional import (
    MAX_SUBJECT,
    Source,
    choose,
    markdown,
    shared_type,
    usable,
)
from relay_domain.manifest import Task
from relay_domain.states import RunState
from relay_store import report as reports

MAX_GOAL = 500
FALLBACKS = {
    Source.GOAL: "The title comes from the task goal.",
    Source.NEUTRAL: "The title says only how many tasks the run holds.",
}


def _goal(text: str) -> str:
    line = " ".join(text.split())
    if len(line) <= MAX_GOAL:
        return line
    return line[:MAX_GOAL].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def _accepted(data: dict[str, Any], task: Task) -> dict[str, Any] | None:
    """The attempt whose candidate the run integrated for `task`, if there is one."""
    steps = {
        step["task_id"]: step["attempt_id"]
        for step in (data["candidate"] or {}).get("integrated", [])
    }
    for entry in data["tasks"]:
        if entry["id"] == task.id:
            return next(
                (item for item in entry["attempts"] if item["attempt_id"] == steps.get(task.id)),
                None,
            )
    return None


def _result(attempt: dict[str, Any] | None) -> dict[str, Any]:
    return (attempt or {}).get("result") or {}


def _title(data: dict[str, Any], tasks: Sequence[Task]) -> tuple[str, Source | None]:
    """The title, and the fallback it came from when a single task could not supply its own."""
    change = shared_type([task.change_type for task in tasks])
    run_id = data["run"]["run_id"][:8]
    noun = "task" if len(tasks) == 1 else "tasks"
    count = f"{len(tasks)} {noun} from run {run_id}"
    if len(tasks) != 1:
        return f"{change.value}: {count}"[:MAX_SUBJECT], None
    result = _result(_accepted(data, tasks[0]))
    chosen = choose(
        change,
        None,
        subject_text=result.get("subject"),
        summary=result.get("summary") or "",
        goal=tasks[0].goal,
        neutral=count,
    )
    return chosen.subject, chosen.source if chosen.source in FALLBACKS else None


def title(data: dict[str, Any], tasks: Sequence[Task]) -> str:
    """A Conventional Commit subject for the run.

    One task uses its accepted attempt's subject, then its summary, then its goal, then a count.
    Several tasks take the type they all share, or feat when they differ, and say how many.
    """
    return _title(data, tasks)[0]


def body(data: dict[str, Any], tasks: Sequence[Task], moved: str) -> str:
    """What changed first, the checks and the cost next, the whole run record folded away."""
    lines = [moved, ""] if moved else []
    lines += ["## What changed", ""]
    accepted = [(task, _accepted(data, task)) for task in tasks]
    for task, attempt in accepted:
        lines += [f"**{task.id}**", ""]
        lines += [_entry(attempt), "", f"Goal: {markdown(_goal(task.goal))}", ""]
    source = _title(data, tasks)[1]
    note = FALLBACKS[source] if source else ""
    if note:
        lines += [note, ""]
    lines += ["## Checks", ""]
    for task, attempt in accepted:
        lines += [
            f"- {task.id}, {check['check_id']}: {check['outcome']}"
            for check in (attempt["checks"] if attempt else [])
        ]
    for check in (data["candidate"] or {}).get("checks", []):
        detail = f" ({markdown(check['detail'])})" if check["detail"] else ""
        lines.append(f"- combined, {check['check_id']}: {check['outcome']}{detail}")
    lines += ["", "## Cost", ""]
    for task, attempt in accepted:
        lines.append(f"- {task.id}: {_cost(attempt)}")
    record = reports.render(data, RunState.COMPLETED_WITH_PR, markdown)
    lines += ["", "<details>", "<summary>Run record</summary>", "", record.rstrip("\n"), ""]
    lines += ["</details>", ""]
    return "\n".join(lines)


def _entry(attempt: dict[str, Any] | None) -> str:
    if attempt is None:
        return "No accepted attempt."
    result = _result(attempt)
    summary = result.get("summary") or ""
    parts = [markdown(summary) if usable(summary) else "The worker's summary was not used."]
    if (attempt.get("evidence") or {}).get("subject_replaced"):
        parts.append("The commit subject was replaced.")
    text = " ".join(parts)
    flagged = [
        f"- {markdown(item['summary'])} ({markdown(item['rationale'])})"
        for item in result.get("flagged") or []
    ]
    if not flagged:
        return text
    return "\n".join(
        [text, "", "The worker flagged these decisions; the checks passed anyway:", *flagged]
    )


def _cost(attempt: dict[str, Any] | None) -> str:
    if attempt is None:
        return "no accepted attempt"
    found = attempt.get("evidence") or {}
    shown = ", ".join(markdown(part) for part in (found.get("model"), found.get("effort")) if part)
    cost = found.get("ledger_usd")
    return (shown or "no model recorded") + (f", ${cost}" if cost else "")

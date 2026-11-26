"""A run as its owner reads it, built only from what the store holds."""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from relay_store.local import LocalStore

OWNER_ZONE = ZoneInfo("America/Los_Angeles")


def build(store: LocalStore, reference: str) -> dict[str, Any]:
    """The run record, its tasks, its inputs, and its history, as plain data."""
    run = store.run(reference)
    manifest = store.manifest(run.input_revision)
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
            }
            for task in manifest.tasks
        ],
        "inputs": store.index(run.input_revision).model_dump(mode="json"),
        "events": [event.model_dump(mode="json") for event in store.events(run.run_id)],
    }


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
        lines.append(f"  {task['id']}  {task['kind']}{after}")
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
        "",
        "## Tasks",
        "",
        "| Task | Kind | Depends on | Environment | Route policy | Model budget | Checks |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *(
            f"| {task['id']} | {task['kind']} | {', '.join(task['depends_on'])} "
            f"| {task['environment']} | {task['route_policy']} | ${task['model_budget_usd']} "
            f"| {', '.join(task['checks'])} |"
            for task in report["tasks"]
        ),
        "",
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
            f"| {_local(event['at'])} | {event['actor']['kind']} {event['actor']['id']} "
            f"| {event['prior_state']} | {event['new_state']} | {event['rationale']} |"
            for event in report["events"]
        ),
        "",
    ]
    return "\n".join(lines)

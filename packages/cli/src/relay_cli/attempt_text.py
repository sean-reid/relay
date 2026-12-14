"""RELAY-ATTEMPT.md: what an opened attempt is and how to run the check that failed."""

import shlex
from collections.abc import Mapping

from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.opening import OpenedAttempt
from relay_domain.tasks import CheckRecord
from relay_domain.text import shown

METADATA = ".relay-attempt"
LOGS = f"{METADATA}/logs"


def log_path(check_id: str) -> str:
    return f"{LOGS}/{check_id}.log"


def failed(opened: OpenedAttempt) -> list[CheckRecord]:
    """The checks that ran and did not pass."""
    return [item for item in opened.attempt.checks if item.outcome is not CheckOutcome.PASSED]


def _status(record: CheckRecord) -> str:
    said = record.outcome.value.replace("_", " ")
    return f"{said}, exit status {record.exit_status}" if record.exit_status is not None else said


def _check_lines(
    record: CheckRecord,
    definition: CheckDefinition | None,
    kept: bool,
    again: str,
    withheld: bool,
) -> list[str]:
    lines = [f"{record.check_id}  {_status(record)}"]
    if record.detail:
        lines.append(f"  detail   {shown(record.detail)}")
    if definition is not None and definition.held_out is not None:
        lines.append("  held out: its files, command and output are not in this checkout")
        return lines
    if record.argv:
        lines.append(f"  argv     {shlex.join(record.argv)}")
    if definition is not None and definition.adapter is CheckAdapter.COMMAND:
        from relay_controller.recheck import docker_command, image_reference

        image = image_reference(definition.environment)
        lines.append(
            f"  image    {image or 'not built here'} ({definition.environment}), "
            f"timeout {definition.timeout_seconds} s"
        )
        if (command := docker_command(definition)) is not None:
            lines += [
                "  by hand, on a copy of the tracked files, in the image's own settings:",
                f"    {command}",
            ]
        lines.append(f"  again    {again} --run-check {record.check_id}")
    if kept:
        lines.append(f"  log      {log_path(record.check_id)}")
    elif withheld:
        lines.append("  log      withheld: a held-out check shares the verification log")
    elif definition is not None and definition.adapter is CheckAdapter.COMMAND:
        lines.append("  log      not kept; running the check again writes it")
    else:
        lines.append("  log      not kept")
    return lines


def describe(opened: OpenedAttempt, branch: str, logs: Mapping[str, bool], again: str) -> str:
    """The file's text. `logs` says for each check whether its recorded log was copied."""
    attempt, task = opened.attempt, opened.task
    state = attempt.state.value + (
        f", {attempt.failure_category.value}" if attempt.failure_category else ""
    )
    commit = attempt.result.candidate_commit if attempt.result else None
    definitions = {item.id: item for item in opened.checks}
    lines = [
        f"# Attempt {attempt.attempt_id} of run {opened.run_id}",
        "",
        f"task        {task.id}",
        f"attempt     {attempt.number}, {state}",
        f"repository  {opened.repository}",
        f"source      {opened.source_commit}",
        f"base        {attempt.base_commit}",
        f"commit      {commit}, checked out on branch {branch}",
        "",
        "## Why it was turned down",
        "",
        shown(attempt.detail) or "The record gives no reason.",
        "",
        "## Checks, as the verifier ran them",
        "",
    ]
    for record in attempt.checks:
        lines += _check_lines(
            record,
            definitions.get(record.check_id),
            logs.get(record.check_id, False),
            again,
            record.check_id in opened.no_logs,
        )
        lines.append("")
    if not attempt.checks:
        lines += ["No check ran on this commit.", ""]
    held = sorted(item.id for item in opened.checks if item.held_out is not None)
    if held:
        lines += [
            f"Held-out checks ({', '.join(held)}) are not run here and their files are "
            "never written to the checkout.",
            "",
        ]
    lines += [
        "The docker command gives the image, no network, a read-only root and the memory and tmp "
        "limits. It does not mount the installed dependencies or apply the output and tree "
        "limits; only --run-check does, and only it runs the exported commit as the verifier "
        "did.",
        "",
    ]
    return "\n".join(lines)

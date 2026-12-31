"""The title and body of a run's pull request.

The body is short. It holds the owner's description, or one line for each task when there is
none, and before that every sentence the owner has to read: a base that moved, a task that is
not here, a check that did not pass, a decision a worker flagged. What went well is not listed;
the whole record is one command away.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from relay_domain.acceptance import CheckOutcome
from relay_domain.breaker import BreakerRecord, probe_text
from relay_domain.commandline import relay_command
from relay_domain.conventional import (
    MAX_SUBJECT,
    choose,
    plain,
    prose,
    shared_type,
    subject,
    title_problem,
)
from relay_domain.credentials import credential_start
from relay_domain.manifest import RunManifest, Task
from relay_domain.tasks import REUSED_FROM
from relay_domain.worksource import source_line
from relay_publish import flagging

MAX_NAMED = 10
MAX_GOAL = 100
MAX_DETAIL = 200
MAX_TITLED = 3
ALL_PASSED = "All checks passed on {each} and on the combined result."
OUTCOMES = {
    CheckOutcome.FAILED: "failed",
    CheckOutcome.NOT_RUN: "was not run",
    CheckOutcome.INCONCLUSIVE: "gave no verdict",
    CheckOutcome.ENVIRONMENT_ERROR: "could not run because of an environment error",
}
UNFINISHED = {
    "failed": "failed",
    "cancelled": "was cancelled",
    "blocked": "is blocked",
    "accepted": "was accepted but its work did not reach the combined result",
}


def rendered_title(text: str | None) -> str | None:
    """The owner's title as the pull request has it, or None when none is left to use.

    Control characters and credentials are removed, and a reference or a mention is dropped
    without a backslash, since the title becomes a commit subject.
    """
    if text is None:
        return None
    shown = plain(flagging.screened(text, owner=True))
    return shown if title_problem(shown) is None else None


def rendered_description(text: str | None) -> str | None:
    """The owner's description as one escaped line, or None when no words are left."""
    if text is None:
        return None
    shown = prose(flagging.screened(text, owner=True))
    return shown if any(char.isalnum() for char in shown) else None


def text_problems(manifest: RunManifest) -> list[str]:
    """What stops the manifest's title or description from being used as written."""
    problems = []
    for name, value in (
        ("pull_title", manifest.pull_title),
        ("pull_description", manifest.pull_description),
    ):
        start = credential_start(value) if value is not None else None
        if start is not None:
            problems.append(f'{name} looks like it holds a credential (it starts with "{start}")')
    return problems


@dataclass(frozen=True)
class _Standing:
    """A task as the run left it: the attempt whose candidate was integrated, if there is one."""

    task: Task
    attempt: dict[str, Any] | None
    step: dict[str, Any] | None
    state: str | None


def _standing(data: dict[str, Any], tasks: Sequence[Task]) -> list[_Standing]:
    steps = {step["task_id"]: step for step in (data["candidate"] or {}).get("integrated", [])}
    entries = {entry["id"]: entry for entry in data["tasks"]}
    found = []
    for task in tasks:
        entry = entries.get(task.id) or {}
        step = steps.get(task.id)
        attempt = next(
            (
                item
                for item in entry.get("attempts", [])
                if step and item["attempt_id"] == step["attempt_id"]
            ),
            None,
        )
        found.append(_Standing(task, attempt, step, (entry.get("record") or {}).get("state")))
    return found


def _result(attempt: dict[str, Any] | None) -> dict[str, Any]:
    return (attempt or {}).get("result") or {}


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _joined(names: Sequence[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _names(ids: Sequence[str], room: int) -> str | None:
    """The task ids as a phrase of at most `room` characters, with a count of the rest."""
    for shown in range(min(len(ids), MAX_TITLED), 0, -1):
        rest = len(ids) - shown
        text = _joined(ids[:shown]) if not rest else f"{', '.join(ids[:shown])} and {rest} more"
        if len(text) <= room:
            return text
    return None


def _fallback_title(data: dict[str, Any], standing: Sequence[_Standing]) -> str:
    tasks = [item.task for item in standing]
    change = shared_type([task.change_type for task in tasks])
    run_id = data["run"]["run_id"][:8]
    count = f"{_count(len(tasks), 'task')} from run {run_id}"
    if len(tasks) == 1:
        result = _result(standing[0].attempt)
        return choose(
            change,
            None,
            subject_text=flagging.screened(result.get("subject") or "", lines=True),
            summary=flagging.screened(result.get("summary") or "", lines=True),
            goal=flagging.screened(tasks[0].goal, owner=True, lines=True),
            neutral=count,
        ).subject
    named = _names([task.id for task in tasks], MAX_SUBJECT - len(f"{change.value}: "))
    return subject(change, named or count) or f"{change.value}: {count}"


def _present(standing: Sequence[_Standing]) -> list[_Standing]:
    return [item for item in standing if item.attempt is not None]


def title(data: dict[str, Any], manifest: RunManifest) -> str:
    """A Conventional Commit subject for the run.

    The owner's title when every task is in the pull request. Otherwise the tasks that are
    named: one task by its worker's subject, its summary, its goal or a count; several by their
    ids, with a count of the rest.
    """
    standing = _standing(data, manifest.tasks)
    present = _present(standing)
    owner = rendered_title(manifest.pull_title)
    if owner and len(present) == len(standing):
        return owner
    return _fallback_title(data, present or standing)


def _unfinished(item: _Standing) -> str:
    if item.state is None:
        return f"Task {item.task.id} was not run, so it is not in this pull request."
    words = UNFINISHED.get(item.state, "is not finished")
    return f"Task {item.task.id} {words}, so it is not in this pull request."


def _missing(missing: Sequence[_Standing], owner_text: bool) -> list[str]:
    lines = flagging.capped(missing, _unfinished, "tasks")
    if owner_text:
        lines.append(
            "The title and description written before the run describe all of it, "
            "so they are not used here."
        )
    return lines


def _unchecked(who: str, check_id: str, record: dict[str, Any] | None, commit: str | None) -> str:
    """The sentence for a check that did not pass on `who`, or an empty one when it did."""
    if record is None:
        return f"Check {prose(check_id)} was not run on {who}."
    outcome = record["outcome"]
    if outcome == CheckOutcome.PASSED:
        if commit and record.get("commit") not in (None, commit):
            return (
                f"Check {prose(check_id)} passed on another commit than the one in this pull "
                f"request, on {who}."
            )
        return ""
    words = OUTCOMES.get(outcome) or f"ended as {prose(str(outcome))}"
    sentence = f"Check {prose(check_id)} {words} on {who}."
    if detail := flagging.clipped(flagging.screened(record.get("detail") or ""), MAX_DETAIL):
        said = prose(detail)
        sentence += f" It said: {said}" + ("" if said.endswith((".", "!", "?")) else ".")
    return sentence


def _check_lines(
    who: str, expected: Sequence[str], records: Sequence[dict[str, Any]], commit: str | None
) -> list[str]:
    lines = []
    for check_id in expected:
        mine = [record for record in records if record["check_id"] == check_id]
        worst = next((r for r in mine if r["outcome"] != CheckOutcome.PASSED), None)
        shown = worst or (mine[0] if mine else None)
        line = _unchecked(who, check_id, shown, commit)
        if line:
            lines.append(line)
    return lines


def _problems(data: dict[str, Any], standing: Sequence[_Standing]) -> list[str]:
    lines = []
    for item in standing:
        if item.attempt is not None:
            commit = (item.step or {}).get("candidate_commit")
            lines += _check_lines(
                f"task {item.task.id}", item.task.acceptance_checks, item.attempt["checks"], commit
            )
    candidate = data["candidate"]
    if candidate is None:
        return [*lines, "The combined result was not checked."]
    expected = list(dict.fromkeys(c for item in standing for c in item.task.acceptance_checks))
    lines += _check_lines(
        "the combined result", expected, candidate["checks"], candidate.get("head")
    )
    return lines


def _satisfied(present: Sequence[_Standing]) -> list[str]:
    """A sentence for each task whose attempt changed no file because earlier work had done it."""
    return flagging.capped(
        [item for item in present if (item.attempt or {}).get("satisfied_earlier")],
        lambda item: (
            f"Task {item.task.id} was already done by earlier work in this run, "
            "so its commit adds no change."
        ),
        "tasks",
    )


def _not_run_again(data: dict[str, Any]) -> list[str]:
    """The sentence for the combined checks that took a task's pass instead of running again."""
    checks = (data["candidate"] or {}).get("checks", [])
    taken = [
        check
        for check in checks
        if check["outcome"] == CheckOutcome.PASSED
        and (check.get("detail") or "").startswith(REUSED_FROM)
    ]
    if not taken:
        return []
    if len(taken) == 1:
        return [
            f"1 of the {len(checks)} combined checks was not run again, "
            "because its inputs had not changed since its task passed it."
        ]
    return [
        f"{len(taken)} of the {len(checks)} combined checks were not run again, "
        "because their inputs had not changed since each task passed them."
    ]


def _probes(data: dict[str, Any]) -> list[str]:
    """The paragraph on what the breaker tried: how many probes, the breaks that failed again
    first, then the findings only the model claims. Empty when the step did not run."""
    found = data.get("breaker")
    if found is None or found.get("damaged"):
        return []
    record = BreakerRecord.model_validate(found)
    pointer = f"{record.cost_text} Each probe is in `{relay_command('report')} {data['run']['run_id']}`.".strip()
    ends = {"capped": "its budget ran out first", "unfinished": "it did not finish"}
    if not record.probes:
        why = ends.get(record.ended, "it reported nothing")
        return [f"A model tried to break the combined result, but {why}. {pointer}"]
    head = f"A model tried to break the combined result with {_count(len(record.probes), 'probe')}"
    stopped = f", and {ends[record.ended]}" if record.ended in ends else ""
    ordered = [*record.reproduced, *record.claims]
    if not ordered:
        return [f"{head} and found nothing{stopped}. {pointer}"]
    head += f"{stopped}."
    if record.reproduced:
        head += f" {len(record.reproduced)} failed again when run a second time."
    if record.claims:
        many = len(record.claims) != 1
        head += (
            f" {_count(len(record.claims), 'finding')} {'are' if many else 'is'} the model's "
            f"{'claims' if many else 'claim'}, which nothing has confirmed."
        )
    lines = flagging.capped(
        ordered, lambda probe: "- " + probe_text(probe, flagging.screened), "probes"
    )
    return [f"{head} {pointer}", *lines]


def _named(present: Sequence[_Standing], total: int) -> list[str]:
    """One line for each task in the pull request, up to `MAX_NAMED`, headed by how many there are."""
    if not present:
        return []
    count = _count(total, "task")
    head = (
        f"The run has {count}:"
        if len(present) == total
        else (f"This pull request holds {len(present)} of the run's {count}:")
    )
    lines = [
        f"- {item.task.id}: {prose(flagging.clipped(flagging.screened(item.task.goal, owner=True), MAX_GOAL))}"
        for item in present[:MAX_NAMED]
    ]
    if len(present) > MAX_NAMED:
        lines.append(f"- and {len(present) - MAX_NAMED} more")
    return [head, *lines]


def body(
    data: dict[str, Any],
    manifest: RunManifest,
    moved: str,
    closing: bool = True,
    evidence: Sequence[str] = (),
) -> str:
    """What the owner has to read first, then what the run did, then where the record is.

    The sentences about a moved base, a task that is not here, a check that did not pass and a
    decision a worker flagged come first, so nothing that needs a decision is hidden. Then
    comes the owner's description, or a line for each task, and "All checks passed" only when
    the records say it: every task is here, every check a task or the run names has a passed
    record, on the commit that is in the pull request. The source line follows, then a "Closes #N"
    line for each issue the owner named, only when `closing` is set (the pull request targets the
    default branch), every task is here and every check passed. `evidence` is the paragraph on
    what the checks prove, written by `checkevidence`, and follows the task lines. At most `flagging.MAX_LISTED` sentences
    are written for each kind, so the body stays far under GitHub's size limit.
    """
    standing = _standing(data, manifest.tasks)
    present = _present(standing)
    missing = [item for item in standing if item.attempt is None]
    blocks = [[moved]] if moved else []
    owner_text = bool(manifest.pull_title or manifest.pull_description)
    if missing:
        blocks.append(_missing(missing, owner_text))
    problems = _problems(data, standing)
    if problems:
        blocks.append(flagging.capped(problems, lambda line: line, "checks"))
    flags = [
        flag for item in present for flag in flagging.flags_of(_result(item.attempt), item.task.id)
    ]
    if flags:
        blocks.append(flagging.sentences(flags))
    if satisfied := _satisfied(present):
        blocks.append(satisfied)
    description = None if missing else rendered_description(manifest.pull_description)
    blocks.append([description] if description else _named(present, len(standing)))
    if manifest.work_source:
        blocks.append([source_line(manifest.work_source)])
    if closing and manifest.closes and not missing and not problems:
        blocks.append([f"Closes #{number}" for number in manifest.closes])
    if not missing and not problems:
        each = "the task" if len(standing) == 1 else "each task"
        blocks.append([ALL_PASSED.format(each=each), *_not_run_again(data)])
    blocks.append(list(evidence))
    blocks.append(_probes(data))
    run_id = data["run"]["run_id"]
    blocks.append([f"The full record is in `{relay_command('report')} {run_id}`."])
    return "\n\n".join("\n".join(block) for block in blocks if block) + "\n"

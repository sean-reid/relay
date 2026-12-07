"""The title and body of a run's pull request."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from relay_domain.acceptance import CheckOutcome
from relay_domain.conventional import (
    MAX_SUBJECT,
    Source,
    choose,
    markdown,
    shared_type,
    usable,
)
from relay_domain.manifest import Task
from relay_publish import flagging

MAX_GOAL = 500
MAX_BODY_BYTES = 60_000
RESERVED_BYTES = 400
KEPT, PASSED, GOAL, SUMMARY, COST, HEADER = range(6)
FALLBACKS = {
    Source.GOAL: "The title comes from the task goal.",
    Source.NEUTRAL: "The title says only how many tasks the run holds.",
}


def _goal(text: str) -> str:
    return flagging.clipped(text, MAX_GOAL)


def _accepted_by_task(data: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
    """For each task, the attempt whose candidate the run integrated, if there is one."""
    steps = {
        step["task_id"]: step["attempt_id"]
        for step in (data["candidate"] or {}).get("integrated", [])
    }
    return {
        entry["id"]: next(
            (item for item in entry["attempts"] if item["attempt_id"] == steps.get(entry["id"])),
            None,
        )
        for entry in reversed(data["tasks"])
    }


def _accepted(data: dict[str, Any], task: Task) -> dict[str, Any] | None:
    return _accepted_by_task(data).get(task.id)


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


@dataclass(eq=False)
class _Piece:
    """One block of the body. A piece of rank `KEPT` is never left out; a higher rank goes first."""

    text: str
    rank: int = KEPT
    bullet: bool = False
    task: str = ""


def _assemble(pieces: Sequence[_Piece]) -> str:
    out = ""
    for index, piece in enumerate(pieces):
        if index:
            out += "\n" if piece.bullet and pieces[index - 1].bullet else "\n\n"
        out += piece.text
    return out + "\n"


def _check_line(label: str, check: dict[str, Any], detail: str = "") -> _Piece:
    rank = PASSED if check["outcome"] == CheckOutcome.PASSED else KEPT
    return _Piece(f"- {label}, {check['check_id']}: {check['outcome']}{detail}", rank, bullet=True)


def _pieces(data: dict[str, Any], tasks: Sequence[Task], moved: str) -> list[_Piece]:
    pieces = [_Piece(moved)] if moved else []
    pieces.append(_Piece("## What changed"))
    by_task = _accepted_by_task(data)
    accepted = [(task, by_task.get(task.id)) for task in tasks]
    for task, attempt in accepted:
        summary, flagged = _entry(attempt)
        pieces.append(_Piece(f"**{task.id}**", HEADER, task=task.id))
        pieces.append(_Piece(summary, SUMMARY, task=task.id))
        if flagged:
            pieces.append(_Piece("\n".join(flagged), task=task.id))
        goal = f"Goal: {markdown(_goal(task.goal))}"
        pieces.append(_Piece(goal, GOAL, task=task.id))
    source = _title(data, tasks)[1]
    if source:
        pieces.append(_Piece(FALLBACKS[source]))
    pieces.append(_Piece("## Checks"))
    for task, attempt in accepted:
        pieces += [_check_line(task.id, check) for check in (attempt["checks"] if attempt else [])]
    for check in (data["candidate"] or {}).get("checks", []):
        detail = f" ({markdown(check['detail'])})" if check["detail"] else ""
        pieces.append(_check_line("combined", check, detail))
    pieces.append(_Piece("## Cost"))
    for task, attempt in accepted:
        pieces.append(_Piece(f"- {task.id}: {_cost(attempt)}", COST, bullet=True, task=task.id))
    return pieces


def _left_out(gone: Sequence[_Piece]) -> str:
    counts = Counter(piece.rank for piece in gone)
    nouns = {
        PASSED: "passed checks",
        GOAL: "goals",
        SUMMARY: "summaries",
        COST: "cost lines",
        HEADER: "task headings",
    }
    parts = [f"{counts[rank]} {noun}" for rank, noun in nouns.items() if counts[rank]]
    return f"Left out to keep this under GitHub's size limit: {', '.join(parts)}."


def _fitted(pieces: list[_Piece], last: _Piece) -> list[_Piece]:
    """`pieces` and `last`, with pieces taken from the end, passed checks first and each task's
    heading last, until the body fits, and a line saying how many went before `last`."""
    room = MAX_BODY_BYTES - len(_assemble([*pieces, last]).encode())
    if room >= 0:
        return [*pieces, last]
    room -= RESERVED_BYTES
    beneath = Counter(piece.task for piece in pieces if piece.rank != HEADER)
    gone: list[_Piece] = []
    for rank in (PASSED, GOAL, SUMMARY, COST, HEADER):
        for piece in reversed(pieces):
            if room >= 0:
                break
            if piece.rank != rank or (rank == HEADER and beneath[piece.task]):
                continue
            gone.append(piece)
            beneath[piece.task] -= 1
            room += len(piece.text.encode()) + 1
    dropped = {id(piece) for piece in gone}
    kept = [piece for piece in pieces if id(piece) not in dropped]
    return [*kept, _Piece(_left_out(gone)), last]


def body(data: dict[str, Any], tasks: Sequence[Task], moved: str) -> str:
    """What changed first, the checks and the cost next, and where the whole record is.

    Past `MAX_BODY_BYTES` whole lines are left out and the body says how many: passed checks
    first, then goals, summaries, cost lines and task headings. The note on a moved base, the
    notes on flagged decisions, the checks that did not pass and the last line always stay.
    """
    run_id = data["run"]["run_id"]
    last = _Piece(f"The whole run record is in `agentctl report {run_id}`.")
    return _assemble(_fitted(_pieces(data, tasks, moved), last))


def _entry(attempt: dict[str, Any] | None) -> tuple[str, list[str]]:
    """The summary of an attempt, and the lines noting the decisions its worker flagged."""
    if attempt is None:
        return "No accepted attempt.", []
    result = _result(attempt)
    summary = result.get("summary") or ""
    parts = [markdown(summary) if usable(summary) else "The worker's summary was not used."]
    if (attempt.get("evidence") or {}).get("subject_replaced"):
        parts.append("The commit subject was replaced.")
    return " ".join(parts), flagging.note(flagging.flags_of(result))


def _cost(attempt: dict[str, Any] | None) -> str:
    if attempt is None:
        return "no accepted attempt"
    found = attempt.get("evidence") or {}
    shown = ", ".join(markdown(part) for part in (found.get("model"), found.get("effort")) if part)
    cost = found.get("ledger_usd")
    return (shown or "no model recorded") + (f", ${cost}" if cost else "")

"""The summary of a run, built from its task records, attempt records, and settled evidence."""

import json
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple

from relay_domain.events import EntityKind
from relay_domain.manifest import BREAKER_TASK
from relay_domain.money import ceil_nanos, from_nanos, to_nanos
from relay_domain.progress import UNDER_WAY
from relay_domain.questions import Question
from relay_domain.quoted import without_quote
from relay_domain.states import RunState, TaskState, is_terminal
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.errors import DamagedBreakerError
from relay_store.evidence import PROVISIONAL_DETAIL, EvidenceStore
from relay_store.metering import USD, fields_of
from relay_store.records import Records
from relay_store.report import evidence_data

SENTENCE_LIMIT = 239
LISTED = 3
WAITING: dict[RunState, str] = {
    RunState.PUBLISHING: "Ready to publish; it waits for you to open the pull request.",
    RunState.PAUSED: "Paused; it waits for you to resume it.",
    RunState.NEEDS_INPUT: "It waits for an answer from you.",
}
NOTHING_TO_SAY = (RunState.COMPLETED_WITH_PR, RunState.MERGED)
RATIONALE = (RunState.FAILED, RunState.INCOMPLETE)
_STUCK = (TaskState.BLOCKED, TaskState.FAILED)


def summarise(records: Records, evidence: EvidenceStore, run_id: str) -> RunSummary:
    """The run's task counts, attempts, settled spend, and what holds it up, as of now.

    Evidence that cannot be read right now raises, so a total never goes out with spend missing.
    Only evidence of an attempt the run has a record of counts, as in the run's report, and an
    attempt still claimed or running in a run that has not ended is left out, as the controller
    leaves it. The breaker's cost counts unless a task of the run has the breaker's name: what its
    saved record says, else what its attempts' evidence says.
    """
    run = records.run(run_id)
    tasks = records.tasks(run_id)
    attempts = [attempt for task in tasks for attempt in records.attempts(run_id, task.task_id)]
    ended = [a for a in attempts if is_terminal(run.state) or a.state not in UNDER_WAY]
    settled = settled_nanos(
        evidence,
        run_id,
        ended,
        breaking(tasks),
        kept_nanos(records, run_id),
        run.breaker_model_usd,
    )
    stamps = [run.updated_at, *(task.updated_at for task in tasks)]
    stamps.extend(attempt.updated_at for attempt in attempts)
    return build(
        run_id,
        run.state,
        tasks,
        sum(settled.values()),
        max(stamps),
        lambda: last_rationale(records, run_id, run.state),
        records.questions(run_id),
    )


class Spent(NamedTuple):
    """What one breaker attempt left in evidence: its cost, whether that is only the most it
    could have cost, and how it ended."""

    nanos: int
    up_to: bool
    outcome: str


def attempt_name(number: int) -> str:
    return f"{BREAKER_TASK}-{number}"


def breaker_spends(evidence: EvidenceStore, run_id: str, budget: Decimal) -> list[Spent]:
    """What each breaker attempt that left evidence cost, in the order they ran. Evidence that
    cannot be read counts as the whole `budget`."""
    found: list[Spent] = []
    cap = to_nanos(budget)
    while (
        stored := evidence.read_one(run_id, BREAKER_TASK, attempt_name(len(found) + 1))
    ) is not None:
        try:
            data = json.loads(stored.body or b"")
        except ValueError:
            data = None
        nanos, up_to = breaker_spend(data if isinstance(data, dict) else None, cap)
        outcome = data.get("outcome") if isinstance(data, dict) else None
        found.append(Spent(nanos, up_to, outcome if isinstance(outcome, str) else ""))
    return found


def breaker_key(attempt_id: str) -> str:
    """Where a breaker attempt's cost sits among the attempts', which no attempt id can take."""
    return f"{BREAKER_TASK}/{attempt_id}"


def breaking(tasks: Iterable[TaskRecord]) -> bool:
    """Whether the breaker's evidence is the run's own: no task of the run has its name."""
    return all(task.task_id != BREAKER_TASK for task in tasks)


def kept_nanos(records: Records, run_id: str) -> int | None:
    """What the run's saved breaker record says the step cost, None when there is no usable one.
    The record is where the breaker's attempts were added up under one rule, so the report and
    the summary read the same number."""
    try:
        held = records.breaker(run_id)
    except DamagedBreakerError:
        return None
    return None if held is None else to_nanos(held.spent_usd)


def breaker_spend(data: dict[str, Any] | None, budget: int = 0) -> tuple[int, bool]:
    """What a breaker attempt's evidence says it cost, and whether that is only the most it could
    have cost. Final evidence gives its settled ledger. Evidence of an attempt that did not finish
    gives the funds it held. Evidence that is absent or whose figures are wrong gives `budget`,
    which is 0 when the caller has none to give."""
    if data is None:
        return budget, True
    ledger, held = data.get("ledger_nanos"), data.get("held_nanos", 0)
    if not (isinstance(ledger, int) and isinstance(held, int)) or min(ledger, held) < 0:
        return budget, True
    if isinstance(ledger, bool) or isinstance(held, bool):
        return budget, True
    if data.get("detail") == PROVISIONAL_DETAIL:
        return held, True
    return ledger, False


def settled_nanos(
    evidence: EvidenceStore,
    run_id: str,
    attempts: Iterable[AttemptRecord],
    breaker: bool = False,
    kept: int | None = None,
    budget: Decimal | None = None,
) -> dict[str, int]:
    """Each attempt's settled cost in nanodollars, read from one listing of the run's
    evidence. With `breaker`, the breaker's too, which has no attempt record: `kept` when the
    run's breaker record gave one, else each breaker attempt's evidence, read one object at a
    time, where `budget`, the run's breaker budget, is what evidence that cannot be read counts
    as. A run with none has no breaker step, and its breaker evidence counts only where it can
    be read."""
    data = evidence_data(evidence, run_id)
    held = {key: fields_of(each) for key, each in data.items()}
    found: dict[str, int] = {}
    for attempt in attempts:
        cost = held.get((attempt.task_id, attempt.attempt_id), {}).get("ledger_usd")
        found[attempt.attempt_id] = ceil_nanos(Decimal(cost)) if cost else 0
    if breaker and kept is not None:
        found[breaker_key("record")] = kept
    if breaker and kept is None and budget is not None:
        for number, spent in enumerate(breaker_spends(evidence, run_id, budget), 1):
            found[breaker_key(attempt_name(number))] = spent.nanos
    elif breaker and kept is None:
        for (task_id, attempt_id), each in data.items():
            if task_id == BREAKER_TASK:
                found[breaker_key(attempt_id)] = breaker_spend(each)[0]
    return found


def nanos_of(data: dict[str, object] | None) -> int:
    """The settled cost one evidence object records; none when it is damaged or has no cost."""
    cost = None if data is None else data.get("ledger_usd")
    return ceil_nanos(Decimal(cost)) if isinstance(cost, str) and USD.fullmatch(cost) else 0


def build(
    run_id: str,
    state: RunState,
    tasks: Iterable[TaskRecord],
    nanos: int,
    stamp: datetime,
    rationale: Callable[[], str | None],
    questions: Iterable[Question] = (),
) -> RunSummary:
    held = tuple(tasks)
    counts = Counter(task.state for task in held)
    return RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks={state: counts[state] for state in TaskState},
        attempts=sum(task.attempts for task in held),
        settled_usd=from_nanos(nanos),
        blocker=blocker(state, held, rationale, questions),
        updated_at=stamp,
    )


def refresh(records: Records, evidence: EvidenceStore, run_id: str) -> str | None:
    """Save a fresh summary of the run. None when it was saved, else the type of what failed.

    Never raises, and never returns a store's own message, which can name a table or bucket.
    A summary that was not saved leaves the last one in place, and the next save repairs it.
    """
    try:
        records.save_summary(summarise(records, evidence, run_id))
    except Exception as error:
        return type(error).__name__
    return None


def blocker(
    state: RunState,
    tasks: Iterable[TaskRecord],
    rationale: Callable[[], str | None],
    questions: Iterable[Question] = (),
) -> str | None:
    """One sentence under 240 characters on what holds the run up, or None."""
    if state in NOTHING_TO_SAY:
        return None
    held = tuple(tasks)
    if state is RunState.CANCELLED:
        return _cancelled(held)
    waiting = [question for question in questions if question.pending]
    if waiting:
        return _asking(waiting)
    stopped = any(task.state is TaskState.CANCELLED and task.blocker for task in held)
    stuck = [task for task in held if task.state in _STUCK]
    if stuck and not (stopped and state in RATIONALE):
        return _stuck(stuck)
    if state in RATIONALE:
        return _plain(rationale() or "", SENTENCE_LIMIT) or None
    return WAITING.get(state)


def last_rationale(records: Records, run_id: str, state: RunState) -> str | None:
    moves = [
        event
        for event in records.events(run_id)
        if event.entity is EntityKind.RUN and event.new_state == state.value
    ]
    return moves[-1].rationale if moves else None


def _cancelled(tasks: tuple[TaskRecord, ...]) -> str:
    kept = sum(task.state is TaskState.ACCEPTED for task in tasks)
    if not kept:
        return "Cancelled."
    noun = "task stays" if kept == 1 else "tasks stay"
    return f"Cancelled; {kept} accepted {noun} on its branch."


def _asking(waiting: list[Question]) -> str:
    names = list(dict.fromkeys(question.task_id for question in waiting))
    more = len(names) - LISTED
    tail = f" and {more} more" if more > 0 else ""
    noun = "question waits" if len(waiting) == 1 else "questions wait"
    return _plain(
        f"{len(waiting)} {noun} for your answer, on {', '.join(names[:LISTED])}{tail}.",
        SENTENCE_LIMIT,
    )


def _stuck(stuck: list[TaskRecord]) -> str:
    groups = []
    for state in _STUCK:
        names = [task.task_id for task in stuck if task.state is state]
        if names:
            more = len(names) - LISTED
            tail = f" and {more} more" if more > 0 else ""
            groups.append(f"{state.value}: {', '.join(names[:LISTED])}{tail}")
    head = "; ".join(groups)
    reason = _plain(without_quote(max(stuck, key=lambda task: task.updated_at).blocker), 10_000)
    lead = f"{head}, latest reason: "
    room = SENTENCE_LIMIT - len(lead)
    if not reason or room < 20:
        return _plain(head, SENTENCE_LIMIT)
    return lead + _plain(reason, room)


def _plain(text: str, limit: int) -> str:
    one = " ".join(text.split())
    return one if len(one) <= limit else one[: limit - 3].rstrip() + "..."

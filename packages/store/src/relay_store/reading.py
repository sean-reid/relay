"""What the controller's loop and a reader of the store alone both learn from the records, read without writing."""

import re
from datetime import datetime
from typing import NamedTuple

from relay_domain.control import NEVER_PAUSED, StoreControl, Wanted, applicable
from relay_domain.deadline_stop import stop_due
from relay_domain.events import EntityKind
from relay_domain.held import Held, hold_spans_of
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.workability import Workability, resumable_in, workability_of
from relay_store.claims import RUN_ID
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError, StoreError, StoreUnavailableError
from relay_store.inputs import Inputs
from relay_store.records import LIST_LIMIT_MAX, Records
from relay_store.scratch import Scratch

_RUN_DIRECTORY = re.compile(RUN_ID)


class Wish(NamedTuple):
    """What the owner asked of a run, and whether the controller still has to carry it out."""

    wanted: Wanted | None
    pending: bool


def read_store(control: ControlRecords | None) -> StoreControl | None:
    """The store's control, or None when it is damaged. No control records means never paused."""
    if control is None:
        return NEVER_PAUSED
    try:
        return control.store_control()
    except DamagedControlError:
        return None


def read_wish(control: ControlRecords, run: RunRecord) -> Wish | None:
    """The owner's request for the run, or None when it cannot be read."""
    try:
        asked = control.control(run.run_id)
    except DamagedControlError:
        return None
    return Wish(None if asked is None else asked.wanted, applicable(asked, run.state))


def hold_spans(records: Records, run_id: str, store: StoreControl | None, now: datetime) -> Held:
    """The run's own pause spans from its events, then the store's spans."""
    return hold_spans_of(records.events(run_id), store, now)


def resumable_tasks(
    records: Records, run_id: str
) -> tuple[tuple[Question, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    """The pending questions of the blocked tasks, the blocked tasks with every question
    answered, and the damaged questions of blocked tasks."""
    return resumable_in(
        records.tasks(run_id), records.questions(run_id), records.damaged_questions(run_id)
    )


def workability(records: Records, run: RunRecord) -> Workability:
    """Whether the run can be worked. Only a run waiting for input reads its records."""
    if run.state is not RunState.NEEDS_INPUT:
        return workability_of(run, (), (), ())
    return workability_of(
        run,
        records.tasks(run.run_id),
        records.questions(run.run_id),
        records.damaged_questions(run.run_id),
        cut_question(records, run.run_id),
    )


def cut_question(records: Records, run_id: str) -> str | None:
    """The question the run's candidate waits on after too many cut checks, if any."""
    candidate = records.candidate(run_id)
    return None if candidate is None else candidate.cut_question


def workable(records: Records, run_id: str) -> bool:
    """Whether running the controller or the worker on the run would move it."""
    return workability(records, records.run(run_id)).workable


def owes_stop(
    records: Records,
    inputs: Inputs,
    run: RunRecord,
    now: datetime,
    store: StoreControl | None,
    hours: int | None = None,
) -> bool:
    """Whether a carry would stop the run for its deadline, which no hold may delay.

    `store` is the store's control as the caller read it, None when it is damaged. `hours` is the
    manifest's deadline when the caller already has it.
    """
    if hours is None:
        hours = inputs.manifest(run.input_revision).execution.deadline_hours
    return stop_due(
        run,
        hours,
        records.tasks(run.run_id),
        records.questions(run.run_id),
        now,
        hold_spans(records, run.run_id, store, now),
    )


def reached_publishing(records: Records, run_id: str) -> datetime | None:
    """When the run's latest move to publishing happened, from its audit events."""
    moves = [
        event.at
        for event in records.events(run_id)
        if event.entity is EntityKind.RUN and event.new_state == RunState.PUBLISHING.value
    ]
    return max(moves, default=None)


def _whole_listing(records: Records) -> tuple[list[RunRecord], list[str]]:
    runs: list[RunRecord] = []
    damaged: list[str] = []
    before = None
    while True:
        page = records.runs(LIST_LIMIT_MAX, before)
        runs.extend(page.runs)
        damaged.extend(page.damaged)
        if page.next is None:
            return runs, damaged
        before = page.next


def list_runs(
    records: Records, scratch: Scratch | None, tolerant: bool = False
) -> tuple[list[RunRecord], list[str]]:
    """Every run, and the ids of the runs whose record does not load.

    The listing failing for any reason but a damaged record raises. A damaged record is only
    told apart on the file store, where each run's directory can be read on its own, and on
    DynamoDB, whose listing skips an item that does not load and names its run. `tolerant`
    counts an unreadable file as damaged too.
    """
    listing_errors = (StoreError, ValueError, OSError) if tolerant else (StoreError,)
    record_errors = (StoreError, ValueError, OSError) if tolerant else (StoreError, ValueError)
    try:
        return _whole_listing(records)
    except listing_errors as error:
        if isinstance(error, StoreUnavailableError) or scratch is None or not scratch.journaled:
            raise
    runs: list[RunRecord] = []
    damaged: list[str] = []
    root = scratch.runs
    for directory in sorted(root.glob("*")) if root.is_dir() else ():
        if _RUN_DIRECTORY.fullmatch(directory.name) and directory.is_dir():
            try:
                runs.append(records.run(directory.name))
            except record_errors:
                damaged.append(directory.name)
    return runs, damaged

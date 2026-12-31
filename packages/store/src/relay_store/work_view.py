"""The runs a reader of the store alone can judge, as the views `next_work` takes.

It reads and never writes: a blocked task with no question is work, since only a running loop
writes the question, and a damaged record is named, not repaired. Importing it pulls in nothing
above the domain and the store's own records.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple

from relay_domain.choice import Asked, RunView, asked_of
from relay_domain.control import StoreControl
from relay_domain.held import holds_every_run, stored_month
from relay_domain.manifest import publishes_automatically
from relay_domain.publishing import current_request, retry_not_before
from relay_domain.questions import next_default
from relay_domain.runs import RunRecord
from relay_domain.states import CARRIED, RunState, is_terminal
from relay_domain.work import Due, Month, Why, next_work
from relay_domain.workability import unasked_blocked, workability_of
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError, StoreError, StoreUnavailableError
from relay_store.inputs import Inputs
from relay_store.reading import (
    cut_question,
    list_runs,
    owes_stop,
    reached_publishing,
    read_store,
    read_wish,
)
from relay_store.records import Records, sort_key
from relay_store.scratch import Scratch


@dataclass(frozen=True)
class StoredView:
    """A live run's view and the version of the run record it was read from."""

    run_id: str
    version: int
    view: RunView


class _Facts(NamedTuple):
    automatic: bool
    deadline_hours: int


@dataclass(frozen=True)
class StoreViews:
    """Every live run's view, the month's hold, and what could not be read.

    A run whose records or whose request do not load is in `damaged` and has no view. A listing that failed on a
    damaged record, with no way to tell which, has `listed` false. Either way the answer over
    `views` alone is not the whole store's: use `due`. `damaged_versions` holds the version of the
    run record each damaged run was read at, None when the record itself could not be read.
    """

    views: tuple[StoredView, ...]
    month: Month
    damaged: tuple[str, ...] = ()
    listed: bool = True
    damaged_versions: Mapping[str, int | None] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.listed and not self.damaged

    def runs(self) -> list[RunView]:
        return [stored.view for stored in self.views]

    def due(self, cutover: datetime, now: datetime) -> Due:
        """Whether any run has work, work now when something could not be read.

        A loop that is started reports what it cannot read, so an incomplete answer starts it.
        """
        if not self.complete:
            return Due(True, None, Why.WORK)
        return next_work(self.runs(), cutover, now, self.month)


def store_views(
    records: Records,
    inputs: Inputs,
    control: ControlRecords,
    now: datetime,
    scratch: Scratch | None = None,
) -> StoreViews:
    """A view of every live run from the store's records alone, oldest submission first.

    A damaged or unreadable record is reported in the result, never raised. Only a store that
    cannot be reached raises (`StoreUnavailableError`), and a caller reads that as "start the
    machine". `scratch` lets the file store name which run record is damaged. The listing pages
    through every run ever submitted.
    """
    store = read_store(control)
    month = stored_month(store)
    try:
        listed, damaged = list_runs(records, scratch, tolerant=True)
    except StoreUnavailableError:
        raise
    except (StoreError, ValueError, OSError):
        return StoreViews((), month, listed=False)
    facts: dict[str, _Facts] = {}
    found: list[StoredView] = []
    versions: dict[str, int | None] = dict.fromkeys(damaged)
    for run in sorted((run for run in listed if not is_terminal(run.state)), key=sort_key):
        try:
            view = _view(records, inputs, control, run, now, store, month, facts)
        except StoreUnavailableError:
            raise
        except (StoreError, ValueError, OSError):
            damaged.append(run.run_id)
            versions[run.run_id] = run.version
            continue
        found.append(StoredView(run.run_id, run.version, view))
    return StoreViews(tuple(found), month, tuple(damaged), damaged_versions=versions)


def _view(
    records: Records,
    inputs: Inputs,
    control: ControlRecords,
    run: RunRecord,
    now: datetime,
    store: StoreControl | None,
    month: Month,
    known: dict[str, _Facts],
) -> RunView:
    wish = read_wish(control, run)
    if wish is None:
        raise DamagedControlError(f"the request for run {run.run_id} cannot be read")
    paused = holds_every_run(store)
    decided = wish.pending or paused
    workable = False
    default_at = None
    asked, automatic = Asked.NO, False
    reached = retry = None
    if not decided and run.state is RunState.NEEDS_INPUT:
        workable, default_at = _workable(records, run)
    if not decided and run.state is RunState.PUBLISHING:
        request = current_request(records.publish_request(run.run_id), run)
        asked, retry = asked_of(request), retry_not_before(request)
        automatic = request is None and _facts(inputs, run, known).automatic
        reached = reached_publishing(records, run.run_id) if automatic else None
    due = default_at is not None and default_at <= now
    carries = run.state in CARRIED or (run.state is RunState.NEEDS_INPUT and (workable or due))
    stop = False
    if not decided and carries and run.state is not RunState.VERIFYING and month.holding(now):
        hours = _facts(inputs, run, known).deadline_hours
        stop = owes_stop(records, inputs, run, now, store, hours)
    return RunView.from_store(
        run.state,
        workable=workable,
        asked=asked,
        automatic=automatic,
        reached_publishing=reached,
        publish_not_before=retry,
        wanted=wish.wanted,
        control_pending=wish.pending,
        control_damaged=False,
        store_paused=paused,
        stop_due=stop,
        default_at=default_at,
    )


def _workable(records: Records, run: RunRecord) -> tuple[bool, datetime | None]:
    """Whether a run waiting for input has anything to start, and when a question it waits on
    takes its default. A blocked task with no question counts: the loop's healing writes the
    question, and nothing else would start it."""
    tasks = records.tasks(run.run_id)
    questions = records.questions(run.run_id)
    damaged = records.damaged_questions(run.run_id)
    found = workability_of(run, tasks, questions, damaged, cut_question(records, run.run_id))
    workable = found.workable or unasked_blocked(tasks, questions, damaged)
    return workable, next_default(found.waiting)


def _facts(inputs: Inputs, run: RunRecord, known: dict[str, _Facts]) -> _Facts:
    if run.input_revision not in known:
        manifest = inputs.manifest(run.input_revision)
        known[run.input_revision] = _Facts(
            publishes_automatically(manifest.policy.publication),
            manifest.execution.deadline_hours,
        )
    return known[run.input_revision]

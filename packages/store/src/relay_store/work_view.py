"""The runs a reader of the store alone can judge, as the views `next_work` takes.

It reads and never writes: a blocked task with no question is judged as the loop judges it after
healing, and a damaged record is named, not repaired. Importing it pulls in nothing above the
domain and the store's own records.
"""

from dataclasses import dataclass
from datetime import datetime

from relay_domain.choice import Asked, RunView, asked_of
from relay_domain.control import StoreControl
from relay_domain.held import holds_every_run, month_of
from relay_domain.manifest import publishes_automatically
from relay_domain.publishing import current_request, retry_not_before
from relay_domain.runs import RunRecord
from relay_domain.states import CARRIED, RunState, is_terminal
from relay_domain.work import Month
from relay_store.control import ControlRecords
from relay_store.errors import StoreError
from relay_store.inputs import Inputs
from relay_store.reading import (
    list_runs,
    owes_stop,
    reached_publishing,
    read_store,
    read_wish,
    workability,
)
from relay_store.records import Records, sort_key
from relay_store.scratch import Scratch


@dataclass(frozen=True)
class StoredView:
    """A live run's view and the version of the run record it was read from."""

    run_id: str
    version: int
    view: RunView


@dataclass(frozen=True)
class StoreViews:
    """Every live run's view, the month's hold, and the runs that could not be read.

    A run whose records do not load is in `damaged` and has no view; the answer over `views`
    alone is not the whole store's while `damaged` is not empty.
    """

    views: tuple[StoredView, ...]
    month: Month
    damaged: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.damaged

    def runs(self) -> list[RunView]:
        return [stored.view for stored in self.views]


def store_views(
    records: Records,
    inputs: Inputs,
    control: ControlRecords,
    now: datetime,
    scratch: Scratch | None = None,
) -> StoreViews:
    """A view of every live run from the store's records alone, oldest submission first.

    `scratch` lets the file store tell a damaged run record from a failed listing; without it
    a listing that fails raises. Any other store error on the listing raises too. A run whose
    own records do not load is reported in `damaged`.
    """
    listed, damaged = list_runs(records, scratch)
    store = read_store(control)
    month = month_of(store, now)
    automatic: dict[str, bool] = {}
    found: list[StoredView] = []
    for run in sorted((run for run in listed if not is_terminal(run.state)), key=sort_key):
        try:
            view = _view(records, inputs, control, run, now, store, month, automatic)
        except (StoreError, ValueError):
            damaged.append(run.run_id)
            continue
        found.append(StoredView(run.run_id, run.version, view))
    return StoreViews(tuple(found), month, tuple(damaged))


def _view(
    records: Records,
    inputs: Inputs,
    control: ControlRecords,
    run: RunRecord,
    now: datetime,
    store: StoreControl | None,
    month: Month,
    automatic: dict[str, bool],
) -> RunView:
    publishing = run.state is RunState.PUBLISHING
    request = current_request(records.publish_request(run.run_id), run) if publishing else None
    auto = publishing and request is None and _automatic(inputs, run, automatic)
    wish = read_wish(control, run)
    return RunView.from_store(
        run.state,
        workable=run.state is RunState.NEEDS_INPUT and workability(records, run).workable,
        asked=asked_of(request) if publishing else Asked.NO,
        automatic=auto,
        reached_publishing=reached_publishing(records, run.run_id) if auto else None,
        publish_not_before=retry_not_before(request) if publishing else None,
        wanted=None if wish is None else wish.wanted,
        control_pending=wish is not None and wish.pending,
        control_damaged=wish is None,
        store_paused=holds_every_run(store),
        stop_due=_owes_stop(records, inputs, run, now, store, month),
    )


def _automatic(inputs: Inputs, run: RunRecord, known: dict[str, bool]) -> bool:
    if run.input_revision not in known:
        manifest = inputs.manifest(run.input_revision)
        known[run.input_revision] = publishes_automatically(manifest.policy.publication)
    return known[run.input_revision]


def _owes_stop(
    records: Records,
    inputs: Inputs,
    run: RunRecord,
    now: datetime,
    store: StoreControl | None,
    month: Month,
) -> bool:
    """Whether a carry would stop the run for its deadline, asked only where a month hold would
    otherwise keep that carry back."""
    if not month.holding(now) or run.state not in CARRIED or run.state is RunState.VERIFYING:
        return False
    return owes_stop(records, inputs, run, now, store)

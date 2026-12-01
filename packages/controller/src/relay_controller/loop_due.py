"""What the loop tells `next_work` that its views do not already hold: the month and the deadlines."""

from dataclasses import replace
from datetime import datetime

from relay_controller.held import MONTH_ACTOR, deadline_with, hold_spans
from relay_controller.holds import owes_stop
from relay_controller.loop_steps import RunView
from relay_controller.stopping import EXPIRING
from relay_domain.control import StoreControl
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.work import NOT_HELD, Month, month_end
from relay_store.backend import Backend


def month_of(store: StoreControl | None) -> Month:
    """The month hold the store's control says is in force: a pause the month limit set."""
    if store is None or not (store.paused and store.changed_by == MONTH_ACTOR):
        return NOT_HELD
    return Month(True, month_end(store.changed_at))


def with_deadline(
    backend: Backend, run: RunRecord, view: RunView, now: datetime, store: StoreControl | None
) -> RunView:
    """`view` with whether a carry would stop the run for its deadline, and the deadline.

    A hold on carries lets a run through that is owed its stop, and looks at a queued or running
    run again at its deadline; neither is known without reading the run's questions and events.
    """
    if view.state is RunState.VERIFYING:
        return view
    stop_due = owes_stop(backend.records, backend.inputs, run, now, store)
    if run.state not in EXPIRING:
        return replace(view, stop_due=stop_due)
    hours = backend.inputs.manifest(run.input_revision).execution.deadline_hours
    held = hold_spans(backend.records, run.run_id, store, now)
    deadline = deadline_with(
        run.submitted_at, hours, backend.records.questions(run.run_id), now, held
    )
    return replace(view, stop_due=stop_due, deadline=deadline)

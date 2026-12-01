"""What the loop tells `next_work` that its views do not already hold: the month and the stops."""

from dataclasses import replace
from datetime import datetime

from relay_controller.held import month_hold_began
from relay_controller.holds import owes_stop
from relay_controller.loop_steps import RunView
from relay_domain.control import StoreControl
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.work import NOT_HELD, Month, month_end
from relay_store.backend import Backend


def month_of(store: StoreControl | None, now: datetime) -> Month:
    """The month hold the store's control says is in force: a pause the month limit set.

    The hook holds until the month after `now`, for as long as the pause lasts.
    """
    if store is None or month_hold_began(store) is None:
        return NOT_HELD
    return Month(True, month_end(now))


def with_stop_due(
    backend: Backend, run: RunRecord, view: RunView, now: datetime, store: StoreControl | None
) -> RunView:
    """`view` with whether a carry would stop the run for its deadline.

    A hold on carries lets through a run that is owed its stop, which is known only from the
    run's questions and events.
    """
    if view.state is RunState.VERIFYING:
        return view
    return replace(view, stop_due=owes_stop(backend.records, backend.inputs, run, now, store))

"""The newest act of the owner on each run the loop parked, read from the store.

An owner acts on a run by asking for a pause, a resume, or a cancel, or by answering one of its
questions; either leaves a time on a record. The store-wide switch counts for every run. A record
that cannot be read counts as an act now, so the machine starts and the loop reports it.
"""

from datetime import datetime

from relay_domain.events import ActorKind
from relay_domain.lifecycle import Sleep
from relay_store.control import ControlRecords
from relay_store.errors import DamagedRecordError, StoreError, StoreUnavailableError
from relay_store.records import Records
from relay_store.work_view import StoreViews


def newest_owner_acts(
    records: Records,
    control: ControlRecords,
    sleep: Sleep,
    views: StoreViews,
    now: datetime,
) -> dict[str, datetime | None]:
    """The time of the owner's latest act on each live run the sleep record parked.

    A run with no act maps to None. Runs not parked are left out. A damaged run counts when its
    record is listed or is named among the damaged, so an act on it ends its park.
    """
    parked = {entry.run_id for entry in sleep.parked}
    named = [stored.run_id for stored in views.views] + list(views.damaged)
    wanted = [run_id for run_id in named if run_id in parked]
    if not wanted:
        return {}
    everywhere = _store_act(control, now)
    return {
        run_id: _latest(everywhere, _run_act(records, control, run_id, now)) for run_id in wanted
    }


def _store_act(control: ControlRecords, now: datetime) -> datetime | None:
    try:
        held = control.store_control()
    except StoreUnavailableError:
        raise
    except StoreError:
        return now
    return held.changed_at if held.changed_by.kind is ActorKind.OWNER else None


def _run_act(
    records: Records, control: ControlRecords, run_id: str, now: datetime
) -> datetime | None:
    try:
        times: list[datetime] = []
        try:
            asked = control.control(run_id)
        except DamagedRecordError:
            asked = None
        if asked is not None:
            times.append(asked.requested_at)
        if records.damaged_questions(run_id):
            return now
        times.extend(
            question.answered_at
            for question in records.questions(run_id)
            if question.answered_at is not None
        )
    except StoreUnavailableError:
        raise
    except StoreError:
        return now
    return max(times, default=None)


def _latest(first: datetime | None, second: datetime | None) -> datetime | None:
    return max((when for when in (first, second) if when is not None), default=None)

"""The runs a loop that is about to sleep leaves for a reader of the store alone to start."""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from relay_controller.damage import Entry
from relay_controller.holds import Hold, deferred_until
from relay_domain.choice import RunView
from relay_domain.lifecycle import PARKED_LIMIT, Parked
from relay_domain.lifecycle import Why as Parking
from relay_domain.states import RunState
from relay_domain.work import next_work
from relay_store.backend import Backend
from relay_store.work_view import StoreViews, store_views

if TYPE_CHECKING:
    from relay_controller.loop import _Loop
    from relay_controller.loop_cycle import Cycle

__all__ = ["parked_runs", "unparked_work", "wake_after", "why_parked"]


def _later(when: datetime | None, now: datetime) -> bool:
    return when is not None and when > now


def why_parked(view: RunView, now: datetime) -> Parking | None:
    """What keeps the loop from a run a reader of the store alone would start, or None when the
    view shows nothing: a hook's hold, a workspace that is not on this disk, or a backoff or rest
    the loop keeps in its own state."""
    if _later(view.carry_held_until, now):
        return Parking.HOLD
    if view.state is RunState.PUBLISHING and not view.held_here:
        return Parking.WORKSPACE
    waits = (
        view.step_not_before,
        view.idle_until,
        view.control_not_before,
        view.publish_not_before,
    )
    if any(_later(wait, now) for wait in waits):
        return Parking.BACKOFF
    return None


def parked_runs(
    loop: "_Loop", done: "Cycle", say: Callable[[str, str], None]
) -> tuple[Parked, ...] | None:
    """Every live run the store alone says has work but the loop's own view says waits, with the
    run record's version read now; None when that cannot be told, or when it is too long to keep.

    `say(key, line)` tells a reason once. Anything that makes the answer uncertain is None: a run
    whose records cannot be read and that the loop has not yet held back from, a run that
    appeared or ended since the cycle, or a wait with no reason the record can hold. The reader
    of the store then starts the machine for it. A run the loop has found damaged for long enough
    at its current record version is parked as damaged, whatever the store's view says of it.
    """
    backend = loop.backend
    try:
        now = loop.clock()
        found = store_views(backend.records, backend.inputs, backend.control, now, backend.scratch)
        views = loop.judged(done).views
    except Exception as error:
        say("parked", f"loop: the runs to leave parked could not be read ({type(error).__name__})")
        return None
    held = loop.damage.ripe()
    if loop.damage.waiting(now):
        say("damaged", "loop: a run's records cannot be read, so the loop does not exit idle")
        return None
    if not found.listed or any(
        not _held(held, run_id, found.damaged_versions.get(run_id)) for run_id in found.damaged
    ):
        say("damaged", "loop: a run's records cannot be read, so the loop does not exit idle")
        return None
    gone = {each.run_id for each in found.views if _held(held, each.run_id, each.version)}
    gone |= set(found.damaged)
    stored = {each.run_id: each for each in found.views if each.run_id not in gone}
    views = {run_id: view for run_id, view in views.items() if run_id not in gone}
    if stored.keys() != views.keys():
        say("changed", "loop: the runs changed while the loop decided, so it does not exit idle")
        return None
    cutover = loop.state.cutover_at
    parked = [
        Parked(run_id=run_id, version=_version_of(found, run_id), why=Parking.DAMAGED)
        for run_id in sorted(gone)
    ]
    for run_id, view in views.items():
        read = stored[run_id]
        if not next_work([read.view], cutover, now, found.month).now:
            continue
        why = why_parked(view, now)
        if why is None:
            say(
                f"unexplained/{run_id}", f"loop: run {run_id} waits for no reason a record can hold"
            )
            return None
        parked.append(Parked(run_id=run_id, version=read.version, why=why))
    if len(parked) > PARKED_LIMIT:
        say(
            "limit",
            f"loop: more than {PARKED_LIMIT} runs are parked, so the loop does not exit idle",
        )
        return None
    return tuple(parked)


def wake_after(loop: "_Loop", done: "Cycle", at: datetime | None) -> datetime | None:
    """When the loop must be running again: `at`, the earliest time `due` names, or sooner when a
    held run's deadline falls inside its hold, which `deferred_until` finds. None when only the
    owner can bring work."""
    now = loop.clock()
    wakes = [] if at is None else [at]
    for run_id, view in loop.judged(done).views.items():
        if _later(view.carry_held_until, now):
            assert view.carry_held_until is not None
            hold = Hold("held", view.carry_held_until)
            record = done.views[run_id][0]
            wakes.append(deferred_until(hold, loop.backend, record, now, loop.owner.store))
    return min(wakes, default=None)


def unparked_work(
    backend: Backend, parked: tuple[Parked, ...], cutover: datetime, now: datetime
) -> bool:
    """Whether a reader of the store alone finds work now that `parked` does not cover: a live run
    with work that is not parked at its current version, or records that cannot be read all."""
    try:
        found = store_views(backend.records, backend.inputs, backend.control, now, backend.scratch)
    except Exception:
        return True
    if not found.listed:
        return True
    covered = {(each.run_id, each.version) for each in parked}
    damaged = {each.run_id: each.version for each in parked if each.why is Parking.DAMAGED}
    if any(
        damaged.get(run_id, -1) != found.damaged_versions.get(run_id) for run_id in found.damaged
    ):
        return True
    return any(
        next_work([read.view], cutover, now, found.month).now
        and (read.run_id, read.version) not in covered
        for read in found.views
    )


def _held(held: Mapping[str, Entry], run_id: str, version: int | None) -> bool:
    return run_id in held and held[run_id].version == version


def _version_of(found: StoreViews, run_id: str) -> int | None:
    if run_id in found.damaged_versions:
        return found.damaged_versions[run_id]
    return next(each.version for each in found.views if each.run_id == run_id)

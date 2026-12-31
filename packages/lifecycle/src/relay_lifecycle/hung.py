"""Whether the running machine is hung, and what to do and say about it, from facts already read.

A machine is hung when the store has heard nothing from it for a long time and Systems Manager
has lost it too. Either silence alone is ordinary: a loop past its own limit, a worker the owner
stopped by hand, and a long update all leave the beat quiet on a machine whose agent still
answers. A beating loop with a slot past its limit and a grace is a hung slot: the machine
answers, so the owner is told first and the machine is stopped only if the slot stays over for a
further `SLOT_ESCALATE_AFTER`. Nothing here reads or writes.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from relay_domain.lifecycle import Alert, AlertKind, Beat, LifecycleRecord
from relay_domain.owed_notices import Owed, OwedNotices
from relay_domain.pushover import MAX_BODY
from relay_domain.recoveries import Action, Recoveries
from relay_domain.running_slots import BEAT_SILENT as BEAT_SILENT
from relay_domain.running_slots import RunningSlot, RunningSlots, current_slots
from relay_lifecycle import sentences
from relay_lifecycle.aws import LOST, Ping
from relay_lifecycle.decide import Raise, State, utc_text

NO_BEAT_FOR: Final = timedelta(hours=5)
PING_LOST: Final = timedelta(minutes=10)
FORCE_AFTER: Final = timedelta(minutes=15)
FAILED_AFTER: Final = timedelta(minutes=15)
WINDOW: Final = timedelta(hours=24)
CAP: Final = 2
POWER_OFF_BOUND: Final = timedelta(hours=1)
RESEND_FOR: Final = timedelta(hours=1)
MAX_RESENDS: Final = 4
SLOT_GRACE: Final = timedelta(minutes=15)
SLOT_ESCALATE_AFTER: Final = timedelta(hours=1)
SLOT_KEYED: Final = 8


@dataclass(frozen=True)
class Silence:
    """The store's last sign of this boot: `beat`, or None with `since` the boot's start. A
    `resting` boot wrote its sleep or a stopped beat at `since` and has not powered off."""

    since: datetime
    beat: Beat | None
    resting: bool = False


@dataclass(frozen=True)
class Plan:
    """What a tick does about a hung machine: `stop` the instance (with `force`), then `record`
    the step and tell the owner `notice`. Either part may be absent."""

    stop: bool = False
    force: bool = False
    record: Action | None = None
    notice: Raise | None = None


def silence(launched_at: datetime, record: LifecycleRecord | None, now: datetime) -> Silence | None:
    """How long this boot has been quiet in the store, None when it is not quiet enough to doubt.

    Only a beat written since the boot began counts. A boot younger than `NO_BEAT_FOR` with no
    beat of its own is ordinary: an update is running before the loop starts, whose units end at
    their own timeouts inside that bound. When the latest sign of this boot is a sleep record or
    a beat marked stopped, the loop is powering the machine off, and it is quiet only once
    `POWER_OFF_BOUND` has passed since that sign. A beat written after the sleep means the loop
    runs again, and the ordinary rule applies.

    The longest honest power-off is the stop of the worker unit, `TimeoutStopSec` of 600 s, and
    again its after-stop script under the same limit, then systemd's 90 s shutdown: 1290 s. The
    failsafe powers off a downed worker once it has been down 1800 s, seen on a 300 s timer:
    2490 s at most. `POWER_OFF_BOUND` is longer than both.
    """
    sleep = None if record is None else record.sleep
    found = None if record is None else record.beat
    heard = found if found is not None and found.at >= launched_at else None
    slept = sleep.slept_at if sleep is not None and sleep.slept_at >= launched_at else None
    running = heard is not None and heard.stopped is None and (slept is None or slept < heard.at)
    if heard is not None and running:
        return Silence(heard.at, heard) if now - heard.at >= BEAT_SILENT else None
    marks = [slept] if slept is not None else []
    if heard is not None:
        marks.append(heard.at)
    if marks:
        last = max(marks)
        return Silence(last, heard, True) if now - last >= POWER_OFF_BOUND else None
    return Silence(launched_at, None) if now - launched_at >= NO_BEAT_FOR else None


def hung_slots(
    launched_at: datetime,
    record: LifecycleRecord | None,
    listed: RunningSlots | None,
    now: datetime,
) -> tuple[RunningSlot, ...]:
    """The slots over their limit and `SLOT_GRACE`, the longest over first, on a loop that is
    beating. The list counts only when it was written this boot, less than `BEAT_SILENT` ago and
    after the loop's last sleep record, and the loop's own beat is fresh and not marked stopped.
    """
    current = current_slots(launched_at, record, listed, now)
    if current is None:
        return ()
    over = [slot for slot in current.slots if slot.overdue_since(SLOT_GRACE) <= now]
    return tuple(sorted(over, key=lambda slot: slot.overdue_since(SLOT_GRACE)))


def lost(ping: Ping | None, now: datetime) -> bool:
    """Whether Systems Manager lost the machine at least `PING_LOST` ago."""
    return (
        ping is not None
        and ping.status == LOST
        and (ping.last is None or now - ping.last >= PING_LOST)
    )


def plan(
    state: State,
    launched_at: datetime,
    quiet: Silence,
    ping: Ping | None,
    history: Recoveries | None,
    now: datetime,
) -> Plan:
    """The next step for a quiet machine. A stop is asked once for each boot; a stop that has
    not taken `FORCE_AFTER` later is forced once; a forced stop that has not taken `FAILED_AFTER`
    later is told to the owner and left. `ping` is read only for a boot with no step taken yet.
    A quiet boot already stopping with no step taken is adopted: its stop is recorded, so the
    forcing and the failure follow on the usual clocks, whoever asked for the stop. A third stop
    inside `WINDOW` is not made: the owner is told once and the machine is left."""
    steps = {} if history is None else history.of(launched_at)
    if Action.FAILED in steps or Action.GAVE_UP in steps:
        return Plan()
    if Action.FORCE in steps:
        if now - steps[Action.FORCE].at < FAILED_AFTER:
            return Plan()
        return Plan(record=Action.FAILED, notice=_failed(launched_at, now))
    if Action.STOP in steps:
        if now - steps[Action.STOP].at < FORCE_AFTER:
            return Plan()
        return Plan(stop=True, force=True, record=Action.FORCE)
    if state is State.STOPPING:
        return Plan() if quiet.resting else Plan(record=Action.STOP)
    if state is not State.RUNNING or not lost(ping, now):
        return Plan()
    earlier = [] if history is None else history.stops_since(now - WINDOW)
    if len(earlier) >= CAP:
        return Plan(
            record=Action.GAVE_UP,
            notice=_gave_up(launched_at, _heard(launched_at, quiet), [e.at for e in earlier], now),
        )
    assert ping is not None
    return Plan(stop=True, record=Action.STOP, notice=_stopped(launched_at, quiet, ping, now))


def plan_slot(
    state: State,
    launched_at: datetime,
    slots: tuple[RunningSlot, ...],
    history: Recoveries | None,
    held: Alert | None,
    now: datetime,
) -> Plan:
    """The next step for a machine whose loop beats and whose `slots` are hung, the longest over
    first. The machine
    answers, so no ping is asked. The owner is told once for each boot, and the instance is
    stopped only once the first slot has stayed over for `SLOT_ESCALATE_AFTER`, under the same cap on
    stops as a silent machine. A stop already taken for this boot is followed as `plan` does."""
    steps = {} if history is None else history.of(launched_at)
    if steps:
        return plan(state, launched_at, Silence(now, None), None, history, now)
    if state is not State.RUNNING:
        return Plan()
    slot = slots[0]
    if now < slot.overdue_since(SLOT_GRACE) + SLOT_ESCALATE_AFTER:
        if _told_of(launched_at, slots, held):
            return Plan()
        return Plan(notice=_slot_over(launched_at, slots, now))
    earlier = [] if history is None else history.stops_since(now - WINDOW)
    if len(earlier) >= CAP:
        return Plan(
            record=Action.GAVE_UP,
            notice=_gave_up(launched_at, _slot_heard(slot), [e.at for e in earlier], now),
        )
    return Plan(stop=True, record=Action.STOP, notice=_slot_stopped(launched_at, slot, now))


def due(owed: OwedNotices | None, now: datetime) -> Owed | None:
    """The oldest stop whose notice is owed, made less than `RESEND_FOR` ago and sent again fewer
    than `MAX_RESENDS` times."""
    for entry in () if owed is None else owed.entries:
        if now - entry.at < RESEND_FOR and entry.tries < MAX_RESENDS:
            return entry
    return None


def stopped_again(stop: Owed) -> Raise:
    """The stopped notice for a stop whose first notice did not go out."""
    text = (
        f"relay worker hung. relay stopped the machine at {utc_text(stop.at)}, and it starts "
        "again when there is work."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(stop.launched_at, "stopped"), text)


def _key(launched_at: datetime, suffix: str) -> str:
    return f"no_heartbeat:{launched_at.strftime('%Y%m%dT%H%M%SZ')}:{suffix}"


def _heard(launched_at: datetime, quiet: Silence) -> str:
    beat = quiet.beat
    if quiet.resting:
        return sentences.still_powered(utc_text(quiet.since))
    if beat is None:
        return f"It started at {utc_text(launched_at)} and has not beaten since."
    where = f"in step {beat.step}" if beat.step else "between steps"
    return f"Its last beat was {utc_text(beat.at)}, {where} of cycle {beat.cycle}."


def _stopped(launched_at: datetime, quiet: Silence, ping: Ping, now: datetime) -> Raise:
    seen = "" if ping.last is None else f" at {utc_text(ping.last)}"
    text = (
        f"relay worker hung. {_heard(launched_at, quiet)} Systems Manager lost it{seen}. "
        f"relay stopped the machine at {utc_text(now)}, and it starts again when there is work."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(launched_at, "stopped"), text)


def _failed(launched_at: datetime, now: datetime) -> Raise:
    text = (
        "relay worker is still up after relay stopped it and then forced it to stop, a "
        f"quarter of an hour apiece. Stop it by hand; relay will not try again for this boot. "
        f"Checked {utc_text(now)}."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(launched_at, "failed"), text)


def _gave_up(launched_at: datetime, heard: str, earlier: list[datetime], now: datetime) -> Raise:
    times = " and ".join(utc_text(at) for at in earlier[-CAP:])
    text = (
        f"relay worker hung again and relay did not stop it. {heard} "
        f"relay already stopped a hung machine at {times}, and stops at most {CAP} in a day, "
        f"since a third would be the same hang again. Stop it by hand and look at what it was "
        f"running. Checked {utc_text(now)}."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(launched_at, "gaveup"), text)


def _slot_heard(slot: RunningSlot) -> str:
    hours = slot.limit_seconds / 3600
    task = "" if slot.task_id is None else f" task {slot.task_id}"
    return (
        f"Run {slot.run_id}{task} has been in step {slot.step} since {utc_text(slot.started_at)}, "
        f"past its limit of {hours:g} hours."
    )


def slot_key(launched_at: datetime, slots: tuple[RunningSlot, ...]) -> str:
    """The alert key for this set of hung slots: the tags of up to `SLOT_KEYED` runs or tasks."""
    return _key(launched_at, f"slot:{'.'.join(_tags(slots))}")


def _tags(slots: tuple[RunningSlot, ...]) -> list[str]:
    named = {s.run_id if s.task_id is None else f"{s.run_id}/{s.task_id}" for s in slots}
    return sorted({hashlib.sha256(name.encode()).hexdigest()[:6] for name in named})[:SLOT_KEYED]


def _told_of(launched_at: datetime, slots: tuple[RunningSlot, ...], held: Alert | None) -> bool:
    """Whether the held alert already names every run or task of `slots`; a set that only shrank adds
    nothing to tell."""
    head = _key(launched_at, "slot:")
    if held is None or not held.key.startswith(head):
        return False
    return set(_tags(slots)) <= set(held.key.removeprefix(head).split("."))


def _slot_over(launched_at: datetime, slots: tuple[RunningSlot, ...], now: datetime) -> Raise:
    by = slots[0].overdue_since(SLOT_GRACE) + SLOT_ESCALATE_AFTER
    close = (
        f"The machine still answers, so relay left it. Checked {utc_text(now)}. "
        f"If the first is still stuck at {utc_text(by)}, relay stops the machine."
    )
    named = len(slots)
    while len(text := _stuck_text(slots, named, close)) > MAX_BODY and named > 1:
        named -= 1
    return Raise(AlertKind.NO_HEARTBEAT, slot_key(launched_at, slots), text)


def _stuck_text(slots: tuple[RunningSlot, ...], named: int, close: str) -> str:
    """The stuck-run notice with the first `named` slots in words and the others counted."""
    rest = len(slots) - named
    more = [f"And {rest} more {'is' if rest == 1 else 'are'} stuck."] if rest else []
    heard = [_slot_heard(slot) for slot in slots[:named]]
    return " ".join(["relay worker has a stuck run.", *heard, *more, close])


def _slot_stopped(launched_at: datetime, slot: RunningSlot, now: datetime) -> Raise:
    text = (
        f"relay worker hung. {_slot_heard(slot)} The machine still answers, but the run stayed "
        f"stuck for another hour. relay stopped the machine at {utc_text(now)}, and it starts "
        "again when there is work."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(launched_at, "stopped"), text)

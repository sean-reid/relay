"""Whether the running machine is hung, and what to do and say about it, from facts already read.

A machine is hung when the store has heard nothing from it for a long time and Systems Manager
has lost it too. Either silence alone is ordinary: a loop past its own limit, a worker the owner
stopped by hand, and a long update all leave the beat quiet on a machine whose agent still
answers. Nothing here reads or writes.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from relay_domain.lifecycle import AlertKind, Beat, LifecycleRecord
from relay_domain.owed_notices import Owed, OwedNotices
from relay_domain.recoveries import Action, Recoveries
from relay_lifecycle.aws import LOST, Ping
from relay_lifecycle.decide import Raise, State, utc_text

BEAT_SILENT: Final = timedelta(minutes=20)
NO_BEAT_FOR: Final = timedelta(hours=5)
PING_LOST: Final = timedelta(minutes=10)
FORCE_AFTER: Final = timedelta(minutes=15)
FAILED_AFTER: Final = timedelta(minutes=15)
WINDOW: Final = timedelta(hours=24)
CAP: Final = 2
POWER_OFF_BOUND: Final = timedelta(hours=1)
RESEND_FOR: Final = timedelta(hours=1)
MAX_RESENDS: Final = 4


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
            record=Action.GAVE_UP, notice=_gave_up(launched_at, quiet, [e.at for e in earlier], now)
        )
    assert ping is not None
    return Plan(stop=True, record=Action.STOP, notice=_stopped(launched_at, quiet, ping, now))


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
        return f"The loop stopped at {utc_text(quiet.since)} and the machine has not powered off."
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


def _gave_up(
    launched_at: datetime, quiet: Silence, earlier: list[datetime], now: datetime
) -> Raise:
    times = " and ".join(utc_text(at) for at in earlier[-CAP:])
    text = (
        f"relay worker hung again and relay did not stop it. {_heard(launched_at, quiet)} "
        f"relay already stopped a hung machine at {times}, and stops at most {CAP} in a day, "
        f"since a third would be the same hang again. Stop it by hand and look at what it was "
        f"running. Checked {utc_text(now)}."
    )
    return Raise(AlertKind.NO_HEARTBEAT, _key(launched_at, "gaveup"), text)

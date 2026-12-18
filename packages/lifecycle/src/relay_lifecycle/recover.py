"""The step of a tick that stops a hung machine: read what shows it hung, ask EC2, remember it.

Nothing here may fail a tick over a permission: a call the role refuses is one line in the log
and the tick goes on as it did before this step existed.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain.lifecycle import Alert, LifecycleRecord
from relay_domain.owed_notices import Owed, OwedNotices
from relay_domain.recoveries import Action, Recovery
from relay_domain.running_slots import RunningSlot
from relay_lifecycle.aws import Aws, Halted, Ping
from relay_lifecycle.connection import Store
from relay_lifecycle.deadline import TickDeadlineError
from relay_lifecycle.decide import Instance, Raise, State
from relay_lifecycle.hung import (
    BEAT_SILENT,
    Plan,
    Silence,
    due,
    hung_slots,
    plan,
    plan_slot,
    silence,
    stopped_again,
)
from relay_store.budget import remaining, request_budget
from relay_store.errors import LifecycleRaceError, StoreError

LOG = logging.getLogger("relay_lifecycle")
UNREACHABLE = (ClientError, BotoCoreError, TickDeadlineError)


PING_SECONDS = 4.0
STOP_SECONDS = 6.0
LATE = "recovery: too little time is left before the alert; nothing was asked of AWS"


@dataclass(frozen=True)
class Recovered:
    """What the step did. `notice` is what to tell the owner; `hold` says the machine is still
    quiet and an alert about it is held, so the tick must not clear it. `pending` is a step to
    record once the notice is out, so a notice that was lost is sent again. `owed` is the stop
    whose notice this is, or whose alert is already held; it is forgotten once the notice is out,
    and with `resend` counted before it is sent."""

    notice: Raise | None = None
    hold: bool = False
    step: str | None = None
    pending: Recovery | None = None
    owed: Owed | None = None
    resend: bool = False


def recover(
    aws: Aws,
    store: Store,
    instance_id: str,
    instance: Instance,
    record: LifecycleRecord | None,
    now: datetime,
    problems: list[Exception],
    reserve: float,
) -> Recovered:
    """Work inside what is left of the tick's time less `reserve`, which the alert keeps: with
    less than `STOP_SECONDS` of it nothing is done, and a ping needs `PING_SECONDS` more."""
    launched = instance.launched_at
    if launched is None:
        return Recovered()
    watched = instance.state in (State.RUNNING, State.STOPPING)
    quiet = silence(launched, record, now) if watched else None
    held = None if record is None else record.alert
    prefix = f"no_heartbeat:{launched.strftime('%Y%m%dT%H%M%SZ')}:"
    hold = quiet is not None and held is not None and held.key.startswith(prefix)
    left = remaining()
    spare = None if left is None else left - reserve
    if spare is not None and spare < STOP_SECONDS:
        if quiet is not None:
            LOG.warning(LATE)
        slot_held = held is not None and held.key.startswith(prefix + "slot:")
        return Recovered(hold=hold or (watched and slot_held))
    with request_budget(float("inf") if spare is None else spare):
        return _recover(aws, store, instance_id, instance, quiet, record, held, hold, now, problems)


def _recover(
    aws: Aws,
    store: Store,
    instance_id: str,
    instance: Instance,
    quiet: Silence | None,
    record: LifecycleRecord | None,
    held: Alert | None,
    hold: bool,
    now: datetime,
    problems: list[Exception],
) -> Recovered:
    launched = instance.launched_at
    assert launched is not None
    owing = _owing(store)
    stuck: tuple[RunningSlot, ...] = ()
    if quiet is None:
        stuck = _stuck(store, launched, record, now)
        if not stuck:
            return _resend(owing, held, now, hold)
        hold = held is not None and held.key.startswith(f"no_heartbeat:{launched:%Y%m%dT%H%M%SZ}:")
    try:
        history = store.recoveries.read()
    except StoreError as error:
        LOG.error("recovery cannot read its record: %s", type(error).__name__)
        problems.append(error)
        return Recovered(hold=hold)
    ping: Ping | None = None
    if (
        quiet is not None
        and instance.state is State.RUNNING
        and not (history and history.of(launched))
    ):
        left = remaining()
        if left is not None and left < PING_SECONDS + STOP_SECONDS:
            LOG.warning(LATE)
            return Recovered(hold=hold)
        try:
            ping = aws.ping(instance_id)
        except UNREACHABLE as error:
            _refused("DescribeInstanceInformation", error)
            return Recovered(hold=hold)
        if ping is None:
            LOG.warning("recovery: Systems Manager does not list the machine; it is only alerted")
    if quiet is not None:
        step = plan(instance.state, launched, quiet, ping, history, now)
    else:
        step = plan_slot(instance.state, launched, stuck, history, held, now)
    if step.stop and not _stopped(aws, instance_id, step):
        return Recovered(hold=hold)
    notice = step.notice
    if notice is not None and held is not None and held.key == notice.key:
        notice = None
    if notice is None and step.record is None:
        return _resend(owing, held, now, hold)
    entry = (
        None if step.record is None else Recovery(launched_at=launched, at=now, action=step.record)
    )
    pending = entry if step.record in (Action.FAILED, Action.GAVE_UP) else None
    owes = None
    stopped = entry is not None and entry.action is Action.STOP and notice is not None
    if entry is not None and pending is None and record_step(store, entry, problems) and stopped:
        owes = Owed(launched_at=launched, at=now, tries=0)
        _change(store, now, _adding(owes), "keep")
    name = None if step.record is None else step.record.value
    return Recovered(notice, hold or notice is not None, name, pending, owes)


def _stuck(
    store: Store, launched: datetime, record: LifecycleRecord | None, now: datetime
) -> tuple[RunningSlot, ...]:
    """The hung slots of a loop that beats; an item that is missing, cannot be read, or is stale
    lists none."""
    if record is None or record.beat is None or now - record.beat.at >= BEAT_SILENT:
        return ()
    try:
        listed = store.lifecycle.slots()
    except StoreError as error:
        LOG.error("recovery cannot read the running slots: %s", type(error).__name__)
        return ()
    return hung_slots(launched, record, listed, now)


def _owing(store: Store) -> OwedNotices | None:
    """The stops whose notice is owed; an item that is missing or cannot be read owes nothing."""
    try:
        return store.owed.read()
    except StoreError as error:
        LOG.error("recovery cannot read the owed notices: %s", type(error).__name__)
        return None


def _resend(owing: OwedNotices | None, held: Alert | None, now: datetime, hold: bool) -> Recovered:
    """The oldest owed stopped notice, to be sent again, or only forgotten when the alert held
    already carries it."""
    entry = due(owing, now)
    if entry is None:
        return Recovered(hold=hold)
    notice = stopped_again(entry)
    if held is not None and held.key == notice.key:
        return Recovered(hold=True, owed=entry)
    return Recovered(notice, True, None, None, entry, True)


def count_resend(store: Store, owed: Owed, now: datetime) -> bool:
    """Record one more send of `owed`, before it is made; False when that could not be stored."""

    def counted(entries: tuple[Owed, ...]) -> tuple[Owed, ...]:
        return tuple(
            e.model_copy(update={"tries": e.tries + 1}) if _same(e, owed) else e for e in entries
        )

    return _change(store, now, counted, "count")


def forget_owed(store: Store, owed: Owed, now: datetime) -> None:
    """Drop `owed`, whose notice is out."""
    _change(store, now, lambda entries: tuple(e for e in entries if not _same(e, owed)), "forget")


def _adding(owed: Owed) -> Callable[[tuple[Owed, ...]], tuple[Owed, ...]]:
    def added(entries: tuple[Owed, ...]) -> tuple[Owed, ...]:
        return (*entries, owed)

    return added


def _same(a: Owed, b: Owed) -> bool:
    return (a.launched_at, a.at) == (b.launched_at, b.at)


def _change(
    store: Store,
    now: datetime,
    edit: Callable[[tuple[Owed, ...]], tuple[Owed, ...]],
    what: str,
) -> bool:
    """Apply `edit` to the owed notices, once more after a race. A failure is one line in the log:
    an owed notice may be lost or repeated, a tick is never failed over it."""
    try:
        try:
            store.owed.change(now, edit)
        except LifecycleRaceError:
            store.owed.change(now, edit)
    except StoreError as error:
        LOG.error("recovery did not %s an owed notice: %s", what, type(error).__name__)
        return False
    return True


def record_step(store: Store, entry: Recovery, problems: list[Exception]) -> bool:
    """Store a step, once more after reading again when the record changed meanwhile; whether it
    was stored."""
    try:
        try:
            store.recoveries.add(entry)
        except LifecycleRaceError:
            found = store.recoveries.read()
            if found is None or entry.action not in found.of(entry.launched_at):
                store.recoveries.add(entry)
    except StoreError as error:
        LOG.error("recovery did not record %s: %s", entry.action.value, type(error).__name__)
        problems.append(error)
        return False
    return True


def _stopped(aws: Aws, instance_id: str, step: Plan) -> bool:
    try:
        halted = aws.stop(instance_id, step.force)
    except TickDeadlineError as error:
        halted = Halted(type(error).__name__)
    if halted.error is not None:
        LOG.warning(
            "recovery: EC2 refused StopInstances with %s; a hung machine is only alerted",
            halted.error,
        )
    return halted.error is None


def _refused(call: str, error: Exception) -> None:
    code = (
        error.response["Error"]["Code"] if isinstance(error, ClientError) else type(error).__name__
    )
    LOG.warning("recovery: %s failed with %s; a hung machine is only alerted", call, code)

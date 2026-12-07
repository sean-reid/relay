"""Whether to start the worker machine, and what to tell the owner, from facts already read.

Nothing here reads or writes. The handler gathers the instance, the lifecycle record, the store's
views, and the owner's latest acts; this module only decides.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Final

from relay_domain.lifecycle import (
    SILENT_KEY,
    Alert,
    AlertKind,
    HostUpdate,
    LifecycleRecord,
    Parked,
    Sleep,
    Why,
    still_parked,
)
from relay_domain.start_request import START_LATE
from relay_domain.work import Due
from relay_store.work_view import StoreViews

START_AHEAD: Final = timedelta(minutes=4)
PARK_CAP: Final = timedelta(hours=1)
RUNNING_FOR: Final = START_LATE
BEAT_WITHIN: Final = timedelta(minutes=10)
REFUSED: Final = "manifest_refused:"
REFUSED_NAMED: Final = 5
REFUSED_KEYED: Final = 8
FROM_SLEEP: Final = "sleep:"


class State(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    SHUTTING_DOWN = "shutting-down"
    TERMINATED = "terminated"
    NONE = "none"


class Reason(StrEnum):
    WORK = "work"
    MONTH_LIMIT = "month_limit"
    NO_WORK = "no_work"
    UP = "up"
    STOPPING = "stopping"
    UNSTARTABLE = "unstartable"


@dataclass(frozen=True)
class Instance:
    """The machine as EC2 reports it. `NONE` is a parameter that names no instance."""

    state: State
    launched_at: datetime | None = None


@dataclass(frozen=True)
class Raise:
    kind: AlertKind
    key: str
    text: str


@dataclass(frozen=True)
class Clear:
    pass


@dataclass(frozen=True)
class Remember:
    """Record a fact in the alert slot without telling the owner."""

    kind: AlertKind
    key: str


type Notice = Raise | Clear | Remember


@dataclass(frozen=True)
class Decision:
    """`notice` is what to tell the owner now; `started` is what to tell them once the start the
    decision asks for has been accepted."""

    start: bool
    reason: Reason
    notice: Notice | None = None
    due: Due | None = None
    parked: int = 0
    started: Notice | None = None


def parse_limit(text: str | None) -> Decimal | None:
    """The month limit parameter as a number, None when it is empty or not one."""
    try:
        found = Decimal(text.strip()) if text else None
    except InvalidOperation:
        return None
    return found if found is not None and found.is_finite() else None


def needs_views(instance: Instance, record: LifecycleRecord | None, now: datetime) -> bool:
    """Whether `decide` needs the store's views: only a stopped machine, or one that has run long
    with no fresh beat, can act on what is in the store."""
    if instance.state is State.STOPPED:
        return True
    return (
        instance.state is State.RUNNING and _running_long(instance, now) and not _fresh(record, now)
    )


def decide(
    instance: Instance,
    record: LifecycleRecord | None,
    views: StoreViews | None,
    acts: Mapping[str, datetime | None],
    limit: Decimal | None,
    now: datetime,
    refused: Sequence[str] = (),
) -> Decision:
    """The decision for one tick.

    `acts` holds the newest owner act of each run the sleep record parked; a run missing from it
    counts as acted on. `views` is required when `needs_views` says so. `refused` names the runs
    whose manifest failed its check: they are absent from `views`, count for nothing, and are
    alerted once.
    """
    match instance.state:
        case State.SHUTTING_DOWN | State.TERMINATED | State.NONE:
            return Decision(False, Reason.UNSTARTABLE, _unstartable(instance, record, now))
        case State.STOPPING:
            return Decision(False, Reason.STOPPING)
        case State.PENDING:
            return Decision(False, Reason.UP, cleared(record))
        case State.RUNNING:
            return _running(instance, record, views, acts, now, refused)
    assert views is not None, "a stopped machine is decided on the store's views"
    return _stopped(record, views, acts, limit, now, refused)


def _running(
    instance: Instance,
    record: LifecycleRecord | None,
    views: StoreViews | None,
    acts: Mapping[str, datetime | None],
    now: datetime,
    refused: Sequence[str],
) -> Decision:
    if not needs_views(instance, record, now):
        return Decision(False, Reason.UP, cleared(record))
    if views is None or instance.launched_at is None:
        return Decision(False, Reason.UP, cleared(record))
    sleep = None if record is None else record.sleep
    kept, parked = _without_parked(views, sleep, acts, now)
    due = kept.due(sleep.cutover_at if sleep else now, now)
    if not kept.complete:
        return Decision(False, Reason.UP, None, due, parked)
    if not due.now:
        return Decision(False, Reason.UP, _settled(record, refused, now), due, parked)
    key = f"no_heartbeat:{instance.launched_at.strftime('%Y%m%dT%H%M%SZ')}"
    if record is not None and record.alert is not None and record.alert.key.startswith(key):
        return Decision(False, Reason.UP, None, due, parked)
    return Decision(
        False,
        Reason.UP,
        Raise(AlertKind.NO_HEARTBEAT, key, _silent(instance.launched_at, record, now)),
        due,
        parked,
    )


def _stopped(
    record: LifecycleRecord | None,
    views: StoreViews,
    acts: Mapping[str, datetime | None],
    limit: Decimal | None,
    now: datetime,
    refused: Sequence[str],
) -> Decision:
    sleep = None if record is None else record.sleep
    kept, parked = _without_parked(views, sleep, acts, now)
    due = kept.due(sleep.cutover_at if sleep else now, now)
    settled = _settled(record, refused, now)
    if due.now or (due.at is not None and due.at <= now + START_AHEAD):
        return Decision(True, Reason.WORK, None, due, parked, settled)
    raised = sleep is not None and limit is not None and limit != sleep.limit_usd
    if views.month.holding(now) and raised:
        return Decision(True, Reason.MONTH_LIMIT, None, due, parked, settled)
    return Decision(False, Reason.NO_WORK, settled, due, parked)


def _without_parked(
    views: StoreViews,
    sleep: Sleep | None,
    acts: Mapping[str, datetime | None],
    now: datetime,
) -> tuple[StoreViews, int]:
    """The views without the runs the sleep record parked and that are still parked.

    A run is judged as of `now` plus `START_AHEAD`, so a wake time or the cap that falls inside
    the lead starts the machine early rather than a tick late. A run parked as damaged is judged
    by its record's version, an owner act, and a cap of a day, and a damaged run that entry
    covers leaves `damaged`.
    """
    if sleep is None:
        return views, 0
    parked = {entry.run_id: entry for entry in sleep.parked}
    ahead = now + START_AHEAD
    kept = []
    for stored in views.views:
        entry = parked.get(stored.run_id)
        if (
            entry is not None
            and stored.run_id in acts
            and still_parked(
                entry,
                sleep,
                run_version=stored.version,
                newest_owner_act=acts[stored.run_id],
                now=ahead,
                cap=PARK_CAP,
            )
        ):
            continue
        kept.append(stored)
    damaged = tuple(
        run_id
        for run_id in views.damaged
        if not _damaged_parked(parked.get(run_id), sleep, views, acts, run_id, ahead)
    )
    count = len(views.views) - len(kept) + len(views.damaged) - len(damaged)
    return replace(views, views=tuple(kept), damaged=damaged), count


def _damaged_parked(
    entry: Parked | None,
    sleep: Sleep,
    views: StoreViews,
    acts: Mapping[str, datetime | None],
    run_id: str,
    now: datetime,
) -> bool:
    if entry is None or entry.why is not Why.DAMAGED or run_id not in views.damaged_versions:
        return False
    if run_id not in acts:
        return False
    return still_parked(
        entry,
        sleep,
        run_version=views.damaged_versions[run_id],
        newest_owner_act=acts[run_id],
        now=now,
        cap=PARK_CAP,
    )


def _running_long(instance: Instance, now: datetime) -> bool:
    return instance.launched_at is not None and now - instance.launched_at > RUNNING_FOR


def _fresh(record: LifecycleRecord | None, now: datetime) -> bool:
    return record is not None and record.beat is not None and now - record.beat.at <= BEAT_WITHIN


def cleared(record: LifecycleRecord | None) -> Clear | None:
    """Clear the held alert, unless it names a refused manifest, which only a read of the store can
    say is gone, or a sleep record, which only a later one can say is over."""
    held = None if record is None else record.alert
    kept = held is not None and (held.key.startswith(REFUSED) or _from_sleep_key(held))
    return Clear() if held is not None and not kept else None


def _from_sleep_key(held: Alert) -> bool:
    return held.key.startswith((FROM_SLEEP, SILENT_KEY))


def _settled(
    record: LifecycleRecord | None, refused: Sequence[str], now: datetime
) -> Notice | None:
    """What the owner is told when the store has been read: the refused runs once, else what the
    sleep record calls for, else any held alert is cleared, since the condition it named is over."""
    held = None if record is None else record.alert
    if not refused:
        return _from_sleep(record, held)
    tags = sorted({run_tag(run_id) for run_id in refused})[:REFUSED_KEYED]
    kept = set() if held is None else set(held.key.removeprefix(REFUSED).split("."))
    if held is not None and held.key.startswith(REFUSED) and set(tags) <= kept:
        return None
    shown = sorted(refused)[:REFUSED_NAMED]
    more = f" and {len(refused) - len(shown)} more" if len(refused) > len(shown) else ""
    text = (
        f"relay ignores run {', '.join(shown)}{more}: its manifest does not match its index. "
        "Uploading the same bundle again rewrites the stored manifest."
    )
    return Raise(
        AlertKind.START_FAILED, REFUSED + ".".join(tags), f"{text} Checked {utc_text(now)}."
    )


def _from_sleep(record: LifecycleRecord | None, held: Alert | None) -> Notice | None:
    """The alert the latest sleep record calls for, once. A clean sleep record clears what is
    held; with no sleep record, an alert from an earlier one stays."""
    sleep = None if record is None else record.sleep
    if sleep is None:
        return Clear() if held is not None and not _from_sleep_key(held) else None
    stamp = sleep.slept_at.strftime("%Y%m%dT%H%M%SZ")
    after_one = held is not None and held.key.startswith(SILENT_KEY)
    after_two = held is not None and held.key.startswith(FROM_SLEEP) and "unknown" in held.key
    found = _problems(sleep, (after_one or after_two) and not (held and held.key.endswith(stamp)))
    if found:
        codes = [code for code, _ in found]
        key = f"{FROM_SLEEP}{stamp}:{'.'.join(codes)}"
        if held is not None and (held.key == key or (after_two and codes == ["unknown"])):
            return None
        # An older machine refuses this kind, so it is written only for a record that carries a count.
        kind = AlertKind.DROPPED_NOTICES if found[0][0] == "drop" else AlertKind.UPDATE_FAILED
        text = " ".join(sentence for _, sentence in found)
        return Raise(kind, key, f"{text} Slept {utc_text(sleep.slept_at)}.")
    if sleep.host_update is HostUpdate.UNKNOWN:
        key = f"{SILENT_KEY}{stamp}"
        if held is not None and held.key == key:
            return None
        return Remember(AlertKind.UPDATE_FAILED, key)
    return Clear() if held is not None else None


def _problems(sleep: Sleep, twice: bool) -> list[tuple[str, str]]:
    """What the owner is told about a sleep record, each as a short code and a sentence."""
    found: list[tuple[str, str]] = []
    if sleep.host_update is HostUpdate.OS_FAILED:
        found.append(
            (
                "os",
                "relay worker's host update failed: the operating system package update did "
                "not finish on its last boot.",
            )
        )
    elif sleep.host_update is HostUpdate.CODE_FAILED:
        found.append(
            (
                "code",
                "relay worker's host update failed: the code update did not finish on its last "
                "boot, so the machine may run an older release than the one you released.",
            )
        )
    elif sleep.host_update is HostUpdate.UNKNOWN and twice:
        found.append(
            (
                "unknown",
                "relay worker could not tell whether its host update worked on its last two "
                "boots: the result files were missing or unreadable. This is less certain than "
                "a failed update.",
            )
        )
    if sleep.dropped_notices:
        count = sleep.dropped_notices
        noun = "1 notice" if count == 1 else f"{count} notices"
        found.append(
            (
                "drop",
                f"relay worker did not get {noun} to your phone before it slept. It gave up after "
                "repeated failures or the notification service refused them. The ones it gave "
                "up on are tried again the next time the loop runs.",
            )
        )
    return found


def run_tag(run_id: str) -> str:
    return hashlib.sha256(run_id.encode()).hexdigest()[:8]


def utc_text(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC")


def _silent(launched: datetime, record: LifecycleRecord | None, now: datetime) -> str:
    beat = None if record is None else record.beat
    heard = f"the last beat was {utc_text(beat.at)}" if beat else "it has not beaten once"
    return (
        f"relay worker has work waiting and is not beating: it has run since {utc_text(launched)}, "
        f"{heard}. Checked {utc_text(now)}."
    )


def _unstartable(
    instance: Instance, record: LifecycleRecord | None, now: datetime
) -> Notice | None:
    cause = {
        State.NONE: "the instance parameter names no instance",
        State.TERMINATED: "the instance is terminated",
        State.SHUTTING_DOWN: "the instance is shutting down",
    }[instance.state]
    return failed_start(
        record, instance.state.value, f"relay worker cannot be started: {cause}.", now
    )


def failed_start(
    record: LifecycleRecord | None, code: str, text: str, now: datetime
) -> Raise | None:
    """A START_FAILED notice for `code`, None when the record already holds that alert."""
    key = f"start_failed:{code}"
    if record is not None and record.alert is not None and record.alert.key == key:
        return None
    return Raise(AlertKind.START_FAILED, key, f"{text} First seen {utc_text(now)}.")


def alert_of(notice: Raise, at: datetime) -> Alert:
    return Alert(kind=notice.kind, at=at, key=notice.key)

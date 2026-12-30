"""The worker's lifecycle record, written through the store's own API for the control server."""

from datetime import UTC, datetime, timedelta
from typing import Any

from seed import Seeder

from relay_domain.held import MONTH_ACTOR
from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    Parked,
    Sleep,
    Stopped,
    Why,
)
from relay_domain.running_slots import RunningSlot, RunningSlots, SlotWait

PARKED_RUN = "1" * 64


def route(seeder: Seeder | None, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """Answer the worker control, or None when `path` is not it."""
    if path != "/worker":
        return None
    assert seeder is not None
    write(seeder, body)
    return {}


def write(seeder: Seeder, body: dict[str, Any]) -> None:
    """Replace the record with the state in `body`, or remove it for "none".

    The record is deleted first, which the store documents as always safe, so a state left by an
    earlier test never shows through. "asleep" takes a `reason` of idle, month or owner, and an
    optional `wakeInMinutes` and `sleptMinutesAgo`, and with `lateBeat` the beat the beat timer
    writes just after the sleep; "starting" takes `requestedMinutesAgo`; "working" takes a `step`;
    with `slots`, each a `run`, `minutesAgo`, `limitMinutes` and optional `task`, and `waiting`,
    each a `run`, a `reason` and optional `task`, a working worker also has the slots item; any
    state takes an `alert` kind.
    """
    for sort_key in ("LIFECYCLE", "START", "SLOTS"):
        seeder.dynamodb.delete_item(
            TableName=seeder.table, Key={"pk": {"S": "LIFECYCLE"}, "sk": {"S": sort_key}}
        )
    lifecycle = seeder.backend.lifecycle
    now = datetime.now(UTC)
    state = str(body["state"])
    if state == "working":
        lifecycle.beat(beat(now, body.get("step"), None))
        if body.get("slots") or body.get("waiting"):
            lifecycle.running_slots(listed(now, body))
    elif state == "silent":
        stopped = Stopped.REQUEST if body.get("stopped") else None
        ago = timedelta(minutes=float(body.get("silentMinutes", 10)))
        lifecycle.beat(beat(now - ago, None, stopped))
    elif state == "asleep":
        slept = now - timedelta(minutes=float(body.get("sleptMinutesAgo", 60)))
        reason = str(body.get("reason", "idle"))
        wake = body.get("wakeInMinutes")
        if reason == "month":
            seeder.backend.control.set_store(True, MONTH_ACTOR, now)
        lifecycle.sleep(
            sleep(slept, None if wake is None else now + timedelta(minutes=wake), reason), slept
        )
        if body.get("lateBeat"):
            lifecycle.beat(
                beat(now - timedelta(seconds=10), None, None, slept - timedelta(hours=1))
            )
    elif state == "starting":
        lifecycle.sleep(sleep(now - timedelta(hours=2), None, "idle"), now - timedelta(hours=2))
        lifecycle.start_requested(now - timedelta(minutes=float(body["requestedMinutesAgo"])))
    elif state != "none":
        raise KeyError(state)
    if body.get("alert"):
        lifecycle.alerted(
            Alert(kind=AlertKind(body["alert"]), at=now - timedelta(minutes=5), key="e2e")
        )


def beat(
    at: datetime, step: str | None, stopped: Stopped | None, started_at: datetime | None = None
) -> Beat:
    return Beat(
        at=at,
        host="e2e-machine",
        started_at=started_at or at - timedelta(hours=1),
        cycle=4,
        boot="e2e-boot",
        step=step,
        stopped=stopped,
    )


def sleep(slept_at: datetime, wake_at: datetime | None, reason: str) -> Sleep:
    parked = (Parked(run_id=PARKED_RUN, version=0, why=Why.HOLD),) if reason == "owner" else ()
    return Sleep(
        slept_at=slept_at,
        wake_at=wake_at,
        cutover_at=slept_at - timedelta(days=1),
        parked=parked,
        release="v1.0.0",
        limit_usd="40.00",
        status=0,
        host_update=HostUpdate.OK,
    )


def listed(now: datetime, body: dict[str, Any]) -> RunningSlots:
    return RunningSlots(
        schema_version="1.0",
        at=now,
        host="e2e-machine",
        slots=tuple(
            RunningSlot(
                run_id=slot["run"],
                task_id=slot.get("task"),
                step="carry",
                started_at=now - timedelta(minutes=slot["minutesAgo"]),
                limit_seconds=slot["limitMinutes"] * 60.0,
            )
            for slot in body.get("slots", [])
        ),
        waiting=tuple(
            SlotWait(
                run_id=wait["run"],
                task_id=wait.get("task"),
                reason=wait["reason"],
                since=now - timedelta(minutes=1),
            )
            for wait in body.get("waiting", [])
        ),
    )

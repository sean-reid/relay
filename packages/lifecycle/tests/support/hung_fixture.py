"""Records and ticks the hung-machine tests share."""

from datetime import datetime, timedelta

from relay_domain.lifecycle import Beat, HostUpdate, Sleep
from relay_domain.owed_notices import Owed
from relay_domain.recoveries import Action, Recovery
from relay_domain.running_slots import RunningSlot, RunningSlots
from relay_store.dynamo_items import s
from relay_store.dynamo_lifecycle import PARTITION
from rig_fixture import Rig

LOST = "ConnectionLost"
MIN = timedelta(minutes=1)


def boot(rig: Rig, launched: datetime, beats: tuple[datetime, ...], **fields: object) -> None:
    """The record a machine that started at `launched` leaves: the loop woke two minutes in and
    beat at each of `beats`."""
    rig.store.lifecycle.woke(launched + 2 * MIN)
    for at in beats:
        beat(rig, at, started_at=launched + 2 * MIN, **fields)


def beat(rig: Rig, at: datetime, **fields: object) -> None:
    rig.store.lifecycle.beat(
        Beat.model_validate(
            {"at": at, "host": "relay", "started_at": at, "cycle": 7, "boot": "b1", "step": "carry"}
            | fields
        )
    )


def listed(rig: Rig, at: datetime, *slots: RunningSlot) -> None:
    """The steps the loop had in its slots at `at`, in the item the loop writes beside its beat."""
    rig.store.lifecycle.running_slots(
        RunningSlots(schema_version="1.0", at=at, host="relay", slots=slots)
    )


def sleep_record(rig: Rig, at: datetime) -> None:
    rig.store.lifecycle.sleep(
        Sleep(
            slept_at=at,
            wake_at=None,
            cutover_at=at - timedelta(days=1),
            parked=(),
            release="v1.0.0",
            limit_usd="40.00",
            status=10,
            host_update=HostUpdate.OK,
        ),
        at,
    )


def running(
    rig: Rig,
    now: datetime,
    launched: datetime,
    *,
    state: str = "running",
    ping: tuple[str, datetime | None] | None = None,
    stop: bool | None = None,
    message: bool = False,
) -> dict[str, object]:
    rig.parameters()
    rig.instance(state, launched)
    if ping is not None:
        rig.ping(*ping)
    if stop is not None:
        rig.stop_accepted(force=stop)
    if message:
        rig.message()
    return rig.tick(now)


def asked(rig: Rig) -> list[str]:
    return [n for n in rig.operations if n in ("StopInstances", "DescribeInstanceInformation")]


def stops(rig: Rig) -> list[bool]:
    return [bool(p["Force"]) for n, p in rig.history if n == "StopInstances"]


def add(rig: Rig, launched: datetime, at: datetime, action: Action = Action.STOP) -> None:
    rig.store.recoveries.add(Recovery(launched_at=launched, at=at, action=action))


def owe(rig: Rig, launched: datetime, at: datetime, tries: int = 0) -> None:
    entry = Owed(launched_at=launched, at=at, tries=tries)
    rig.store.owed.change(at, lambda entries: (*entries, entry))


def owing(rig: Rig) -> list[Owed]:
    found = rig.store.owed.read()
    return [] if found is None else list(found.entries)


def stored(rig: Rig, sort_key: str) -> str | None:
    """The text of an item in the lifecycle partition, None when it is not there."""
    records = rig.store.records
    found = records.client.get_item(  # type: ignore[attr-defined]
        TableName=records.table_name,  # type: ignore[attr-defined]
        Key={"pk": s(PARTITION), "sk": s(sort_key)},
        ConsistentRead=True,
    ).get("Item")
    return None if found is None else str(found["record"]["S"])

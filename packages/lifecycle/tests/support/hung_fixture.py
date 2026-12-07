"""Records and ticks the hung-machine tests share."""

from datetime import datetime, timedelta

from relay_domain.lifecycle import Beat, HostUpdate, Sleep
from relay_domain.recoveries import Action, Recovery
from rig_fixture import Rig

LOST = "ConnectionLost"
MIN = timedelta(minutes=1)


def boot(rig: Rig, launched: datetime, beats: tuple[datetime, ...], **fields: object) -> None:
    """The record a machine that started at `launched` leaves: the loop woke two minutes in and
    beat at each of `beats`."""
    began = launched + 2 * MIN
    rig.store.lifecycle.woke(began)
    for at in beats:
        rig.store.lifecycle.beat(
            Beat.model_validate(
                {
                    "at": at,
                    "host": "relay",
                    "started_at": began,
                    "cycle": 7,
                    "boot": "b1",
                    "step": "carry",
                }
                | fields
            )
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


def add(
    rig: Rig, launched: datetime, at: datetime, action: Action = Action.STOP, owed: bool = False
) -> None:
    rig.store.recoveries.add(Recovery(launched_at=launched, at=at, action=action, owed=owed))

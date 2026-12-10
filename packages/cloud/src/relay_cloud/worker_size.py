"""The machine type and data volume size the owner asks for, `--worker-instance-type` and
`--worker-volume-gb`, and the checks that need no call to AWS."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from relay_cloud import prices
from relay_cloud.errors import CloudError
from relay_cloud.prices import DATA_VOLUME_GB, INSTANCE_TYPE
from relay_cloud.settings import Settings

TYPE_FLAG = "--worker-instance-type"
VOLUME_FLAG = "--worker-volume-gb"
MIN_GB, MAX_GB = 64, 500
GRAVITON = re.compile(r"[a-z]+[0-9]+(?:g|gd)\.[a-z0-9-]+")
WHOLE = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class Given:
    """What the flags said, as typed."""

    instance_type: str | None = None
    volume_gb: str | None = None

    @property
    def any(self) -> bool:
        return self.instance_type is not None or self.volume_gb is not None


@dataclass(frozen=True)
class Resize:
    """A machine that is there, and the size it is asked to have."""

    from_type: str
    to_type: str
    from_gb: int
    to_gb: int

    @property
    def type_changes(self) -> bool:
        return self.from_type != self.to_type

    @property
    def volume_grows(self) -> bool:
        return self.to_gb > self.from_gb

    @property
    def any(self) -> bool:
        return self.type_changes or self.volume_grows


def instance_type(text: str) -> str:
    found = text.strip()
    if not GRAVITON.fullmatch(found):
        raise CloudError(
            f"{TYPE_FLAG} {text!r} is not an arm64 Graviton type. The worker runs on arm64, so "
            "pick a type whose family name ends in g or gd, such as t4g.large, m7g.large or "
            "r7g.large. I changed nothing."
        )
    return found


def volume_gb(text: str) -> int:
    found = text.strip()
    if not WHOLE.fullmatch(found):
        raise CloudError(
            f"{VOLUME_FLAG} {text!r} is not a whole number of GB. Pass a number such as 100. "
            "I changed nothing."
        )
    size = int(found)
    if not MIN_GB <= size <= MAX_GB:
        raise CloudError(
            f"{VOLUME_FLAG} {size} is outside what the worker's module accepts, {MIN_GB} to "
            f"{MAX_GB} GB. Pass a number in that range. I changed nothing."
        )
    return size


def validate(given: Given) -> None:
    """Refuses a flag that cannot be right, before anything is read or built."""
    if given.instance_type is not None:
        instance_type(given.instance_type)
    if given.volume_gb is not None:
        volume_gb(given.volume_gb)


def settle(given: Given, stored: Settings | None, held: Mapping[str, Any]) -> tuple[str, int]:
    """The type and volume size to plan: the flag, else what the state holds of a machine that
    is there, else what the install stored, else the defaults. A volume is never asked to be
    smaller than the stored or current size."""
    current_gb = int(held.get("volume_gb") or 0)
    stored_gb = stored.worker_data_volume_gb if stored else 0
    floor = max(current_gb, stored_gb)
    if given.instance_type is not None:
        kind = instance_type(given.instance_type)
    else:
        kind = (
            str(held.get("instance_type") or "")
            or (stored.worker_instance_type if stored else "")
            or INSTANCE_TYPE
        )
    if given.volume_gb is not None:
        size = volume_gb(given.volume_gb)
        if size < floor:
            raise CloudError(
                f"{VOLUME_FLAG} {size} is lower than the data volume's {floor} GB, and a volume "
                f"can only grow. Pass {floor} or more, or leave the flag out to keep its size. "
                "I changed nothing."
            )
    else:
        size = floor or DATA_VOLUME_GB
    return kind, size


def _hourly(kind: str) -> str:
    price = prices.awake_per_hour(kind)
    return f"{prices.money(price)} an hour" if price is not None else f"price not known for {kind}"


def describe(kind: str) -> str:
    shape = prices.size(kind)
    return f"{kind} ({shape})" if shape else kind


def resize_rows(resize: Resize) -> list[tuple[str, str]]:
    """The rows `update` shows for a machine that is resized or whose volume grows."""
    rows = []
    if resize.type_changes:
        rows.append(
            (
                "Worker machine",
                f"stopped now, and its type changes in place from {describe(resize.from_type)} "
                f"to {describe(resize.to_type)}. The apply starts it, so I stop it again "
                "straight after. It runs the same release, and starts when a run needs it. "
                f"Awake it costs {_hourly(resize.to_type)}, with its public IPv4 address, from "
                f"{_hourly(resize.from_type)}.",
            )
        )
    if resize.volume_grows:
        extra = Decimal(resize.to_gb - resize.from_gb) * prices.GP3_GB_MONTH
        rows.append(
            (
                "Worker data volume",
                f"grown in place from {resize.from_gb} GB to {resize.to_gb} GB, and what is on "
                f"it stays. It bills {prices.money(extra)} a month more, awake or not, and can "
                "never be made smaller. The worker grows its filesystem when it next starts.",
            )
        )
    return rows

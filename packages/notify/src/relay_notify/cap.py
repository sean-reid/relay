"""How many messages the function forwards: a cap per hour and per day that survives between calls.

The count is one item under the partition `NOTIFY` in the platform table, so a role can be allowed
to touch that partition and nothing else:

    urgent, ordinary  the epoch seconds of the messages forwarded within the last day, by priority
    told_hour         when the "notices are being dropped" notice last went for the hour's cap
    told_day          the same for the day's cap
    v                 the number of writes, which a write is conditional on

Ordinary messages share the hour's and the day's totals but may use only what is left after the
share reserved for urgent ones, so a flood of ordinary messages never takes an urgent one's place.
Two calls at once cannot both take the last slot: a write only lands if `v` is still what was read.
A stamp ages out of its window on its own; nothing else expires it.
"""

import random
import time
from dataclasses import dataclass, replace
from typing import Any

from botocore.exceptions import ClientError

PARTITION = "NOTIFY"
SORT = "FORWARDED"
HOUR, DAY = 3600, 86400
PER_HOUR, PER_DAY = 30, 200
ORDINARY_PER_HOUR, ORDINARY_PER_DAY = 10, 70
WRITE_TRIES = 10
PAUSE_CAP_SECONDS = 0.25
_CONFLICT = "ConditionalCheckFailedException"


class CapError(Exception):
    """The count could not be read or written."""


class CapBusyError(CapError):
    """Other calls kept changing the count under every try, so no slot was decided."""


def _pause(turn: int) -> None:
    time.sleep(random.uniform(0, min(PAUSE_CAP_SECONDS, 0.01 * 2**turn)))


@dataclass(frozen=True)
class Admitted:
    """A slot taken at `at`; `release` gives it back."""

    at: int


@dataclass(frozen=True)
class Dropped:
    """A cap is reached until `until`, an epoch second. `announce` is true for exactly one caller
    in each window the cap trips in: the one that is to send the notice."""

    until: int
    announce: bool


@dataclass(frozen=True)
class _Count:
    urgent: list[int]
    ordinary: list[int]
    told_hour: int
    told_day: int
    version: int | None


def _numbers(item: dict[str, Any], name: str, floor: int) -> list[int]:
    return sorted(int(e["N"]) for e in item.get(name, {}).get("L", []) if int(e["N"]) > floor)


def _number(item: dict[str, Any], name: str) -> int:
    return int(item.get(name, {}).get("N", 0))


def _resume(stamps: list[int], limit: int, window: int) -> int:
    """When the count of `stamps` falls below `limit`, once the oldest that must go has aged out."""
    return stamps[len(stamps) - limit] + window


class Cap:
    """The cap on forwarded messages, kept in DynamoDB table `table` through `client`."""

    def __init__(self, client: Any, table: str) -> None:
        self._client = client
        self._table = table

    def admit(self, urgent: bool, now: int) -> Admitted | Dropped:
        """Take a slot for one message, or say until when the cap holds it back.

        Raises `CapError` when the count cannot be read or written.
        """
        for turn in range(WRITE_TRIES):
            if turn:
                _pause(turn)
            count = self._read(now)
            full = _judge(count, urgent, now)
            if full is None:
                taken = [*count.urgent, now] if urgent else count.urgent
                kept = count.ordinary if urgent else [*count.ordinary, now]
                if self._write(count, replace(count, urgent=taken, ordinary=kept)):
                    return Admitted(now)
                continue
            until, windows = full
            hour = "hour" in windows and count.told_hour <= now - HOUR
            day = "day" in windows and count.told_day <= now - DAY
            if not (hour or day):
                return Dropped(until, False)
            told = replace(
                count,
                told_hour=now if hour else count.told_hour,
                told_day=now if day else count.told_day,
            )
            if self._write(count, told):
                return Dropped(until, True)
        raise CapBusyError("the count kept changing under the write")

    def release(self, urgent: bool, at: int) -> None:
        """Give back the slot taken at `at`, whose message was not forwarded. Best effort."""
        for turn in range(WRITE_TRIES):
            if turn:
                _pause(turn)
            try:
                count = self._read(at)
                mine = count.urgent if urgent else count.ordinary
                if at not in mine:
                    return
                kept = list(mine)
                kept.remove(at)
                changed = replace(count, urgent=kept) if urgent else replace(count, ordinary=kept)
                if self._write(count, changed):
                    return
            except CapError:
                return

    def _read(self, now: int) -> _Count:
        try:
            found = self._client.get_item(
                TableName=self._table,
                Key={"pk": {"S": PARTITION}, "sk": {"S": SORT}},
                ConsistentRead=True,
            )
            item = found.get("Item")
            if item is None:
                return _Count([], [], 0, 0, None)
            floor = now - DAY
            return _Count(
                _numbers(item, "urgent", floor),
                _numbers(item, "ordinary", floor),
                _number(item, "told_hour"),
                _number(item, "told_day"),
                _number(item, "v"),
            )
        except (ClientError, ValueError, TypeError, AttributeError) as error:
            raise CapError(type(error).__name__) from None

    def _write(self, held: _Count, new: _Count) -> bool:
        """Whether the count was still as read and is now `new`."""
        item = {
            "pk": {"S": PARTITION},
            "sk": {"S": SORT},
            "urgent": {"L": [{"N": str(stamp)} for stamp in new.urgent]},
            "ordinary": {"L": [{"N": str(stamp)} for stamp in new.ordinary]},
            "told_hour": {"N": str(new.told_hour)},
            "told_day": {"N": str(new.told_day)},
            "v": {"N": str((held.version or 0) + 1)},
        }
        options: dict[str, Any] = {"TableName": self._table, "Item": item}
        if held.version is None:
            options["ConditionExpression"] = "attribute_not_exists(pk)"
        else:
            options["ConditionExpression"] = "#v = :held"
            options["ExpressionAttributeNames"] = {"#v": "v"}
            options["ExpressionAttributeValues"] = {":held": {"N": str(held.version)}}
        try:
            self._client.put_item(**options)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == _CONFLICT:
                return False
            raise CapError(type(error).__name__) from None
        return True


def _judge(count: _Count, urgent: bool, now: int) -> tuple[int, frozenset[str]] | None:
    """None when a slot is free, else when one will be and which windows are full."""
    every = sorted([*count.urgent, *count.ordinary])
    hour = [stamp for stamp in every if stamp > now - HOUR]
    ordinary_hour = [stamp for stamp in count.ordinary if stamp > now - HOUR]
    full: list[tuple[str, int]] = []
    if len(hour) >= PER_HOUR:
        full.append(("hour", _resume(hour, PER_HOUR, HOUR)))
    if len(every) >= PER_DAY:
        full.append(("day", _resume(every, PER_DAY, DAY)))
    if not urgent and len(ordinary_hour) >= ORDINARY_PER_HOUR:
        full.append(("hour", _resume(ordinary_hour, ORDINARY_PER_HOUR, HOUR)))
    if not urgent and len(count.ordinary) >= ORDINARY_PER_DAY:
        full.append(("day", _resume(count.ordinary, ORDINARY_PER_DAY, DAY)))
    if not full:
        return None
    return max(until for _, until in full), frozenset(name for name, _ in full)

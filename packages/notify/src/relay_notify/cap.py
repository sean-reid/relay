"""How many messages the function forwards: a cap per hour and per day that survives between calls.

The count is one item under the partition `NOTIFY` in the platform table, so a role can be allowed
to touch that partition and nothing else:

    urgent, ordinary  the epoch seconds of the messages forwarded within the last day, by priority
    told_ordinary     when the notice that ordinary messages are being dropped last went
    told_hour         when the notice that urgent ones are too went for the hour's cap
    told_day          the same for the day's cap
    v                 the number of writes, which a write is conditional on

Ordinary messages share the hour's and the day's totals but may use only what is left after the
share reserved for urgent ones, so a flood of ordinary messages never takes an urgent one's place.
Two calls at once cannot both take the last slot: a write only lands if `v` is still what was read.
A stamp ages out of its window on its own; nothing else expires it.

A drop says which notice is due and `told` records it once Pushover has taken it, so a notice that
did not go is tried by the next drop. Calls racing between the drop and the record may each send
the notice: at most one per call in flight.
"""

import random
import time
from dataclasses import dataclass, replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

PARTITION = "NOTIFY"
SORT = "FORWARDED"
HOUR, DAY = 3600, 86400
PER_HOUR, PER_DAY = 30, 200
ORDINARY_PER_HOUR, ORDINARY_PER_DAY = 10, 70
URGENT_NOTICE_GAP = 3 * HOUR
WRITE_TRIES = 10
PAUSE_CAP_SECONDS = 0.25
ORDINARY, URGENT_HOUR, DAY_MARKER = "told_ordinary", "told_hour", "told_day"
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
class Announce:
    """A notice that is due: `urgent` when urgent messages are dropped too, `day` when the day's
    cap is the one reached, `until` an epoch second, `marker` what `told` records."""

    marker: str
    urgent: bool
    day: bool
    until: int


@dataclass(frozen=True)
class Dropped:
    """A cap is reached until `until`, an epoch second. `urgent` says the dropped message was an
    urgent one. `announce` is the notice due, when one is."""

    until: int
    urgent: bool
    announce: Announce | None


@dataclass(frozen=True)
class _Count:
    urgent: list[int]
    ordinary: list[int]
    told_ordinary: int
    told_hour: int
    told_day: int
    version: int | None

    def told(self, marker: str) -> int:
        return {ORDINARY: self.told_ordinary, URGENT_HOUR: self.told_hour}.get(
            marker, self.told_day
        )


@dataclass(frozen=True)
class _Trip:
    day: bool
    resume: int
    total: bool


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

        Raises `CapError` when the count cannot be read or written, `CapBusyError` when it
        kept changing under every try.
        """
        for turn in range(WRITE_TRIES):
            if turn:
                _pause(turn)
            count = self._read(now)
            trips = _trips(count, urgent, now)
            if not trips:
                taken = [*count.urgent, now] if urgent else count.urgent
                kept = count.ordinary if urgent else [*count.ordinary, now]
                if self._write(count, replace(count, urgent=taken, ordinary=kept)):
                    return Admitted(now)
                continue
            return Dropped(max(t.resume for t in trips), urgent, _due(count, trips, now))
        raise CapBusyError("the count kept changing under the write")

    def told(self, marker: str, now: int) -> bool:
        """Record that the notice for `marker` went. Best effort: False when it could not."""
        for turn in range(WRITE_TRIES):
            if turn:
                _pause(turn)
            try:
                count = self._read(now)
                if self._write(count, _marked(count, marker, now)):
                    return True
            except CapError:
                return False
        return False

    def release(self, urgent: bool, at: int) -> bool:
        """Give back the slot taken at `at`, whose message was not forwarded. Best effort: it
        never raises, and returns False when the slot could not be given back."""
        try:
            for turn in range(WRITE_TRIES):
                if turn:
                    _pause(turn)
                count = self._read(at)
                mine = count.urgent if urgent else count.ordinary
                if at not in mine:
                    return True
                kept = list(mine)
                kept.remove(at)
                changed = replace(count, urgent=kept) if urgent else replace(count, ordinary=kept)
                if self._write(count, changed):
                    return True
        except Exception:
            return False
        return False

    def _read(self, now: int) -> _Count:
        try:
            found = self._client.get_item(
                TableName=self._table,
                Key={"pk": {"S": PARTITION}, "sk": {"S": SORT}},
                ConsistentRead=True,
            )
            item = found.get("Item")
            if item is None:
                return _Count([], [], 0, 0, 0, None)
            floor = now - DAY
            return _Count(
                _numbers(item, "urgent", floor),
                _numbers(item, "ordinary", floor),
                _number(item, ORDINARY),
                _number(item, URGENT_HOUR),
                _number(item, DAY_MARKER),
                _number(item, "v"),
            )
        except (ClientError, BotoCoreError, ValueError, TypeError, AttributeError) as error:
            raise CapError(type(error).__name__) from None

    def _write(self, held: _Count, new: _Count) -> bool:
        """Whether the count was still as read and is now `new`."""
        item = {
            "pk": {"S": PARTITION},
            "sk": {"S": SORT},
            "urgent": {"L": [{"N": str(stamp)} for stamp in new.urgent]},
            "ordinary": {"L": [{"N": str(stamp)} for stamp in new.ordinary]},
            ORDINARY: {"N": str(new.told_ordinary)},
            URGENT_HOUR: {"N": str(new.told_hour)},
            DAY_MARKER: {"N": str(new.told_day)},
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
        except BotoCoreError as error:
            raise CapError(type(error).__name__) from None
        return True


def _marked(count: _Count, marker: str, now: int) -> _Count:
    if marker == ORDINARY:
        return replace(count, told_ordinary=now)
    if marker == URGENT_HOUR:
        return replace(count, told_hour=now)
    return replace(count, told_day=now)


def _trips(count: _Count, urgent: bool, now: int) -> list[_Trip]:
    """The limits a message of this priority runs into, each with when it frees."""
    every = sorted([*count.urgent, *count.ordinary])
    hour = [stamp for stamp in every if stamp > now - HOUR]
    ordinary_hour = [stamp for stamp in count.ordinary if stamp > now - HOUR]
    found: list[_Trip] = []
    if len(hour) >= PER_HOUR:
        found.append(_Trip(False, _resume(hour, PER_HOUR, HOUR), True))
    if len(every) >= PER_DAY:
        found.append(_Trip(True, _resume(every, PER_DAY, DAY), True))
    if not urgent and len(ordinary_hour) >= ORDINARY_PER_HOUR:
        found.append(_Trip(False, _resume(ordinary_hour, ORDINARY_PER_HOUR, HOUR), False))
    if not urgent and len(count.ordinary) >= ORDINARY_PER_DAY:
        found.append(_Trip(True, _resume(count.ordinary, ORDINARY_PER_DAY, DAY), False))
    return found


def _due(count: _Count, trips: list[_Trip], now: int) -> Announce | None:
    """The notice a drop owes, if any: urgent ones first, each kept to its own spacing.

    Urgent-affecting notices are priority 1: one per three hours for the hour's cap and one per
    day for the day's, the latter only when no notice went in the last hour. Ordinary ones, for
    an ordinary limit alone, are one an hour, and not within an hour of an urgent-affecting one.
    """
    recent = max(count.told_ordinary, count.told_hour, count.told_day) > now - HOUR
    totals = [t for t in trips if t.total]
    for day in (False, True):
        mine = [t for t in totals if t.day is day]
        if not mine:
            continue
        marker = DAY_MARKER if day else URGENT_HOUR
        gap = DAY if day else URGENT_NOTICE_GAP
        if count.told(marker) <= now - gap and not (day and recent):
            return Announce(marker, True, day, max(t.resume for t in mine))
    for day in (False, True):
        mine = [t for t in trips if t.day is day and not t.total]
        if not mine:
            continue
        marker = DAY_MARKER if day else ORDINARY
        gap = DAY if day else HOUR
        quiet = count.told_hour <= now - HOUR and not (day and recent)
        if count.told(marker) <= now - gap and quiet:
            return Announce(marker, False, day, max(t.resume for t in mine))
    return None

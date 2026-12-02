"""The token function's rate-limit items in the DynamoDB table, under the partition key `BROKER`.

    RUN#<run id>  `at`: the epoch second a token was last issued for the run
    HOURLY        `stamps`: the epoch seconds of the tokens issued within the last window

The partition is its own so that a role can be allowed to write it and nothing else in the
table. The items carry no index attribute, so run listing never sees them, and only DynamoDB
holds them: the file store has no token function. A write is a conditional PutItem, so two
invocations at once cannot both take the last slot; the list is replaced only if it still is
what was read.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from relay_store.dynamo_io import read
from relay_store.dynamo_items import Item, n, s
from relay_store.errors import StoreError, StoreUnavailableError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PARTITION = "BROKER"
HOURLY_KEY = "HOURLY"
WRITE_TRIES = 3
FUTURE_SLACK_SECONDS = 60
RUN = "run"
HOURLY = "hourly"


@dataclass(frozen=True)
class Counters:
    """When a token was last issued for a run, and when each of the recent ones was issued."""

    run_at: int | None
    stamps: tuple[int, ...]


def run_key(run_id: str) -> str:
    return f"RUN#{run_id}"


def _whole(item: Item | None, name: str) -> int | None:
    if item is None:
        return None
    try:
        return int(item[name]["N"])
    except (KeyError, ValueError) as error:
        raise StoreError(f"a rate-limit item in {PARTITION} is damaged") from error


def _stamps(item: Item | None) -> tuple[int, ...]:
    if item is None:
        return ()
    try:
        return tuple(int(entry["N"]) for entry in item["stamps"]["L"])
    except (KeyError, ValueError) as error:
        raise StoreError(f"the hourly item in {PARTITION} is damaged") from error


def trusted_run_at(counters: Counters, now: int) -> int | None:
    """When a token was last issued for the run, unless that is later than now plus the slack."""
    run_at = counters.run_at
    return run_at if run_at is not None and run_at <= now + FUTURE_SLACK_SECONDS else None


def recent_stamps(counters: Counters, now: int, window_seconds: int) -> list[int]:
    """The tokens issued within the window, leaving out any stamped later than now plus the slack."""
    return [
        stamp
        for stamp in counters.stamps
        if now - window_seconds < stamp <= now + FUTURE_SLACK_SECONDS
    ]


@dataclass(frozen=True)
class Slot:
    """A slot taken at `at`, and when the run's last token was issued before it."""

    at: int
    run_at: int | None


class BrokerCounters:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def read(self, run_id: str) -> Counters:
        counters, _ = self._read(run_id)
        return counters

    def reserve(
        self, run_id: str, now: int, run_seconds: int, hourly_limit: int, window_seconds: int
    ) -> Slot | str:
        """Take one slot for `run_id`, or return RUN or HOURLY for the limit that is reached.

        A stamp or run time later than now plus the slack is ignored and replaced, so a forged
        future value cannot lock anyone out. A slot taken for the hour is given back when the
        run's own limit is lost to a race. Raises StoreError or StoreUnavailableError when the
        items cannot be read or written.
        """
        for _ in range(WRITE_TRIES):
            counters, hourly = self._read(run_id)
            recent = recent_stamps(counters, now, window_seconds)
            run_at = trusted_run_at(counters, now)
            if len(recent) >= hourly_limit:
                return HOURLY
            if run_at is not None and now - run_at < run_seconds:
                return RUN
            if not self._put_hourly(hourly, [*recent, now]):
                continue
            taken = self._put(
                {"pk": s(PARTITION), "sk": s(run_key(run_id)), "at": n(now)},
                "attribute_not_exists(#pk) OR #at <= :cutoff OR #at > :future",
                {"#pk": "pk", "#at": "at"},
                {":cutoff": n(now - run_seconds), ":future": n(now + FUTURE_SLACK_SECONDS)},
            )
            if taken:
                return Slot(now, run_at)
            self._unstamp(now)
            return RUN
        raise StoreUnavailableError("the hourly count kept changing under the write")

    def release(self, run_id: str, slot: Slot) -> bool:
        """Give back a slot whose token was never issued, leaving alone what another taker
        wrote since. Returns False when any part could not be given back."""
        try:
            self._put(
                {"pk": s(PARTITION), "sk": s(run_key(run_id)), "at": n(slot.run_at or 0)},
                "#at = :mine",
                {"#at": "at"},
                {":mine": n(slot.at)},
            )
            return self._unstamp(slot.at)
        except StoreError:
            return False

    def _unstamp(self, at: int) -> bool:
        """Remove one stamp at `at` from the hour, if it is still there."""
        for _ in range(WRITE_TRIES):
            try:
                hourly = self._db._get(PARTITION, HOURLY_KEY, self._db._deadline())
                stamps = list(_stamps(hourly))
            except StoreError:
                return False
            if at not in stamps:
                return True
            stamps.remove(at)
            try:
                if self._put_hourly(hourly, stamps):
                    return True
            except StoreError:
                return False
        return False

    def _read(self, run_id: str) -> tuple[Counters, Item | None]:
        db = self._db
        deadline = db._deadline()
        run = db._get(PARTITION, run_key(run_id), deadline)
        hourly = db._get(PARTITION, HOURLY_KEY, deadline)
        return Counters(_whole(run, "at"), _stamps(hourly)), hourly

    def _put_hourly(self, held: Item | None, stamps: list[int]) -> bool:
        item: Item = {
            "pk": s(PARTITION),
            "sk": s(HOURLY_KEY),
            "stamps": {"L": [n(stamp) for stamp in stamps]},
        }
        if held is None:
            return self._put(item, "attribute_not_exists(#pk)", {"#pk": "pk"}, {})
        return self._put(item, "#stamps = :held", {"#stamps": "stamps"}, {":held": held["stamps"]})

    def _put(self, item: Item, condition: str, names: dict[str, str], values: Item) -> bool:
        """Whether the condition held and the item was written."""
        options: dict[str, Any] = {
            "TableName": self._db.table_name,
            "Item": item,
            "ConditionExpression": condition,
            "ExpressionAttributeNames": names,
        }
        if values:
            options["ExpressionAttributeValues"] = values

        def call() -> bool:
            try:
                self._db.client.put_item(**options)
            except ClientError as error:
                if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    return False
                raise
            return True

        return read(self._db._deadline(), call)

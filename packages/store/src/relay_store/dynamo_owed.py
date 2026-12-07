"""The owed notices in the DynamoDB table: the item `OWED` in the lifecycle partition.

Nothing else reads it, so a function without this item loads every other record unchanged. A
write is a compare-and-set on the text of the record it replaces, or on the item's absence.
"""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from relay_domain.owed_notices import OWED_KEPT, OWED_LIMIT, Owed, OwedNotices
from relay_store.dynamo_io import NOT_THERE, UNKNOWN
from relay_store.dynamo_items import n, s
from relay_store.dynamo_lifecycle import PARTITION
from relay_store.errors import LifecycleRaceError, StoreError, StoreUnavailableError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "OWED"
UNCHANGED = "#record = :record"


class DamagedOwedError(StoreError):
    """The stored owed record does not load."""


class DynamoOwed:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def read(self) -> OwedNotices | None:
        return self._load(self._db._deadline())[0]

    def change(
        self, now: datetime, edit: Callable[[tuple[Owed, ...]], tuple[Owed, ...]]
    ) -> OwedNotices:
        """Store what `edit` makes of the entries, less those older than `OWED_KEPT`. A record that
        does not load is replaced. One try: a record that changed meanwhile raises
        `LifecycleRaceError`."""
        db = self._db
        deadline = db._deadline()
        damaged = False
        try:
            found, text = self._load(deadline)
        except DamagedOwedError:
            found, text, damaged = None, None, True
        entries = edit(() if found is None else found.entries)
        kept = tuple(e for e in entries if now - e.at < OWED_KEPT)[-OWED_LIMIT:]
        made = OwedNotices(
            schema_version="1.0", version=0 if found is None else found.version + 1, entries=kept
        )
        item = {
            "pk": s(PARTITION),
            "sk": s(SORT_KEY),
            "record": s(made.model_dump_json()),
            "version": n(made.version),
        }
        if damaged:
            write = db._put(item)
        elif text is None:
            write = db._put(item, NOT_THERE)
        else:
            write = db._put(item, UNCHANGED, {":record": s(text)})
        failed = db._transact([write], deadline)
        if UNKNOWN in failed:
            raise StoreUnavailableError("the owed record was not confirmed")
        if failed:
            raise LifecycleRaceError("the owed record changed; nothing was written")
        return made

    def _load(self, deadline: float) -> tuple[OwedNotices | None, str | None]:
        item = self._db._get(PARTITION, SORT_KEY, deadline)
        if item is None:
            return None, None
        try:
            text = item["record"]["S"]
            return OwedNotices.model_validate_json(text), text
        except (KeyError, ValueError, TypeError):
            raise DamagedOwedError("the owed record is damaged") from None

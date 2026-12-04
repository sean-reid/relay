"""The recoveries record in the DynamoDB table: the item `RECOVERY` in the lifecycle partition.

The machine loads only the item `LIFECYCLE`, so this one is invisible to it, and the lifecycle
function's role may already write the partition. A write is a compare-and-set on the text of
the record it replaces, or on the item's absence.
"""

from typing import TYPE_CHECKING

from relay_domain.recoveries import ENTRIES_LIMIT, KEPT, Recoveries, Recovery
from relay_store.dynamo_io import NOT_THERE, UNKNOWN
from relay_store.dynamo_items import n, s
from relay_store.dynamo_lifecycle import PARTITION
from relay_store.errors import LifecycleRaceError, StoreError, StoreUnavailableError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "RECOVERY"
UNCHANGED = "#record = :record"


class DamagedRecoveriesError(StoreError):
    """The stored recoveries record does not load."""


class DynamoRecoveries:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def read(self) -> Recoveries | None:
        return self._load(self._db._deadline())[0]

    def add(self, entry: Recovery) -> Recoveries:
        """Store `entry` after the last two days' entries, the newest `ENTRIES_LIMIT` of them. One
        try: a record that changed meanwhile raises `LifecycleRaceError`."""
        db = self._db
        deadline = db._deadline()
        found, text = self._load(deadline)
        kept = () if found is None else tuple(e for e in found.entries if entry.at - e.at < KEPT)
        made = Recoveries(
            schema_version="1.0",
            version=0 if found is None else found.version + 1,
            entries=(*kept, entry)[-ENTRIES_LIMIT:],
        )
        item = {
            "pk": s(PARTITION),
            "sk": s(SORT_KEY),
            "record": s(made.model_dump_json()),
            "version": n(made.version),
        }
        if text is None:
            write = db._put(item, NOT_THERE)
        else:
            write = db._put(item, UNCHANGED, {":record": s(text)})
        failed = db._transact([write], deadline)
        if UNKNOWN in failed:
            raise StoreUnavailableError("the recoveries record was not confirmed")
        if failed:
            raise LifecycleRaceError("the recoveries record changed; nothing was written")
        return made

    def _load(self, deadline: float) -> tuple[Recoveries | None, str | None]:
        item = self._db._get(PARTITION, SORT_KEY, deadline)
        if item is None:
            return None, None
        try:
            text = item["record"]["S"]
            return Recoveries.model_validate_json(text), text
        except (KeyError, ValueError, TypeError):
            raise DamagedRecoveriesError("the recoveries record is damaged") from None

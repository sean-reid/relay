"""A record kept once per run in the DynamoDB table, as one item beside the RUN item.

Functions of `DynamoRecords`, which this module reaches into for its reads and transactions.
"""

import time
from typing import TYPE_CHECKING

from relay_store.dynamo_io import NOT_THERE, exists_write, pause
from relay_store.dynamo_items import run_pk, s
from relay_store.errors import StoreError, StoreUnavailableError, UnknownRunError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

REFUSED = "ConditionalCheckFailed"


def read(db: "DynamoRecords", run_id: str, sort_key: str) -> str | None:
    """The JSON the item holds, or None when the run has none. A missing or non-text `record`
    attribute reads as an empty string, for the caller to find damaged."""
    item = db._get(run_pk(run_id), sort_key, db._deadline())
    if item is None:
        return None
    return str(item.get("record", {}).get("S", ""))


def write_once(db: "DynamoRecords", run_id: str, sort_key: str, record: str, what: str) -> bool:
    """Store `record` unless the run has the item already; False when it has. Raises
    UnknownRunError when the run does not exist."""
    deadline = db._deadline()
    item = {"pk": s(run_pk(run_id)), "sk": s(sort_key), "record": s(record)}
    writes = [exists_write(db.table_name, run_pk(run_id), "RUN"), db._put(item, NOT_THERE)]
    turn = 0
    while True:
        failed = db._transact(writes, deadline)
        if "Unknown" not in failed:
            break
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(f"the {what} of {run_id} may have been written")
        pause(turn)
        turn += 1
    if not failed:
        return True
    if failed[0] == REFUSED:
        raise UnknownRunError(f"no run {run_id}")
    if len(failed) > 1 and failed[1] == REFUSED:
        return False
    raise StoreError(f"the {what} of {run_id} could not be written: {failed}")

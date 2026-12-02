"""The routing advice of a run in the DynamoDB table, item `ADVICE` beside the RUN item.

Functions of `DynamoRecords`, which this module reaches into for its reads and transactions.
"""

import time
from typing import TYPE_CHECKING

from pydantic import ValidationError

from relay_domain.advice import AdviceRecord
from relay_store.dynamo_io import NOT_THERE, exists_write, pause
from relay_store.dynamo_items import run_pk, s
from relay_store.errors import (
    DamagedAdviceError,
    StoreError,
    StoreUnavailableError,
    UnknownRunError,
)

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "ADVICE"
REFUSED = "ConditionalCheckFailed"


def get(db: "DynamoRecords", run_id: str) -> AdviceRecord | None:
    item = db._get(run_pk(run_id), SORT_KEY, db._deadline())
    if item is None:
        return None
    try:
        found = AdviceRecord.model_validate_json(item["record"]["S"])
    except (KeyError, ValidationError):
        found = None
    if found is None or found.run_id != run_id:
        raise DamagedAdviceError(f"the advice of run {run_id} is damaged and cannot be read")
    return found


def save(db: "DynamoRecords", advice: AdviceRecord) -> bool:
    deadline = db._deadline()
    item = {
        "pk": s(run_pk(advice.run_id)),
        "sk": s(SORT_KEY),
        "record": s(advice.model_dump_json()),
    }
    writes = [exists_write(db.table_name, run_pk(advice.run_id), "RUN"), db._put(item, NOT_THERE)]
    turn = 0
    while True:
        failed = db._transact(writes, deadline)
        if "Unknown" not in failed:
            break
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(f"the advice of {advice.run_id} may have been written")
        pause(turn)
        turn += 1
    if not failed:
        return True
    if failed[0] == REFUSED:
        raise UnknownRunError(f"no run {advice.run_id}")
    if len(failed) > 1 and failed[1] == REFUSED:
        return False
    raise StoreError(f"the advice of {advice.run_id} could not be written: {failed}")

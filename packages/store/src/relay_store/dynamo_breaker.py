"""The breaker's findings for a run in the DynamoDB table, item `BREAKER` beside the RUN item.

Functions of `DynamoRecords`, which this module reaches into for its reads and transactions.
"""

from typing import TYPE_CHECKING

from pydantic import ValidationError

from relay_domain.breaker import BreakerRecord
from relay_store import dynamo_once
from relay_store.errors import DamagedBreakerError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "BREAKER"


def get(db: "DynamoRecords", run_id: str) -> BreakerRecord | None:
    held = dynamo_once.read(db, run_id, SORT_KEY)
    if held is None:
        return None
    try:
        found = BreakerRecord.model_validate_json(held)
    except ValidationError:
        found = None
    if found is None or found.run_id != run_id:
        raise DamagedBreakerError(f"the breaker record of run {run_id} is damaged")
    return found


def save(db: "DynamoRecords", record: BreakerRecord) -> bool:
    return dynamo_once.write_once(
        db, record.run_id, SORT_KEY, record.model_dump_json(), "breaker record"
    )

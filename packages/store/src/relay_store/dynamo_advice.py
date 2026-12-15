"""The routing advice of a run in the DynamoDB table, item `ADVICE` beside the RUN item.

Functions of `DynamoRecords`, which this module reaches into for its reads and transactions.
"""

from typing import TYPE_CHECKING

from pydantic import ValidationError

from relay_domain.advice import AdviceRecord
from relay_store import dynamo_once
from relay_store.errors import DamagedAdviceError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "ADVICE"


def get(db: "DynamoRecords", run_id: str) -> AdviceRecord | None:
    held = dynamo_once.read(db, run_id, SORT_KEY)
    if held is None:
        return None
    try:
        found = AdviceRecord.model_validate_json(held)
    except ValidationError:
        found = None
    if found is None or found.run_id != run_id:
        raise DamagedAdviceError(f"the advice of run {run_id} is damaged and cannot be read")
    return found


def save(db: "DynamoRecords", advice: AdviceRecord) -> bool:
    return dynamo_once.write_once(db, advice.run_id, SORT_KEY, advice.model_dump_json(), "advice")

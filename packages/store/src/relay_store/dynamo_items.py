"""The items `DynamoRecords` writes: their keys, attributes, and size limit."""

import hashlib
import re
from typing import TYPE_CHECKING, Any

from relay_domain.events import Event
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord
from relay_store.claims import Claim
from relay_store.errors import StoreError
from relay_store.records import sort_key

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef

    Item = dict[str, AttributeValueTypeDef]
else:
    Item = dict[str, Any]

EVENT_WIDTH = 10
ATTEMPT_LIMIT = 999_999
ITEM_LIMIT = 400 * 1024 - 4096
INDEX_NAME = "gsi1"
INDEX_PARTITION = "RUNS"
CURSOR_FIELDS = frozenset({"pk", "sk", "gsi1pk", "gsi1sk"})


def names(*expressions: str) -> dict[str, str]:
    return {
        token: token[1:] for expression in expressions for token in re.findall(r"#\w+", expression)
    }


def require_fits(item: Item) -> None:
    size = sum(
        len(name.encode()) + len((value.get("S") or value.get("N") or "").encode())
        for name, value in item.items()
    )
    if size > ITEM_LIMIT:
        raise StoreError(
            f"{item['pk']['S']} {item['sk']['S']} is {size} bytes, over the {ITEM_LIMIT} "
            "a DynamoDB item can hold"
        )


def s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


def dump(
    model: Claim
    | RunRecord
    | TaskRecord
    | AttemptRecord
    | CandidateRecord
    | Event
    | PublishRequest,
) -> str:
    return model.model_dump_json()


def run_pk(run_id: str) -> str:
    return f"RUN#{run_id}"


def claim_pk(key: str) -> str:
    return f"KEY#{hashlib.sha256(key.encode()).hexdigest()}"


def record_sk(record: RunRecord | TaskRecord | AttemptRecord) -> str:
    if isinstance(record, RunRecord):
        return "RUN"
    if isinstance(record, TaskRecord):
        return f"TASK#{record.task_id}"
    if record.number > ATTEMPT_LIMIT:
        raise StoreError(f"attempt {record.number} of {record.task_id} is past {ATTEMPT_LIMIT}")
    return attempt_sk(record.task_id, record.number)


def attempt_sk(task_id: str, number: int) -> str:
    return f"ATTEMPT#{task_id}#{number:06d}"


def token_of(item: Item) -> str | None:
    token = item.get("token")
    return None if token is None else token["S"]


def record_item(record: RunRecord | TaskRecord | AttemptRecord, sk: str, token: str) -> Item:
    item: Item = {
        "pk": s(run_pk(record.run_id)),
        "sk": s(sk),
        "record": s(dump(record)),
        "version": n(record.version),
        "state": s(record.state.value),
        "token": s(token),
    }
    if isinstance(record, RunRecord):
        item["gsi1pk"] = s(INDEX_PARTITION)
        item["gsi1sk"] = s(sort_key(record))
    return item


def event_item(event: Event, seq: int) -> Item:
    return {
        "pk": s(run_pk(event.run_id)),
        "sk": s(f"EVENT#{seq:0{EVENT_WIDTH}d}"),
        "event": s(dump(event)),
    }

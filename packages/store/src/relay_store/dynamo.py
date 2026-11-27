"""Run, task, attempt, candidate, and event records in one DynamoDB table.

Keys, all strings in `pk` and `sk`:

    RUN#<run id>      RUN, TASK#<task>, ATTEMPT#<task>#<number>, CANDIDATE, EVENT#<sequence>
    KEY#<sha256 key>  CLAIM

The RUN item also holds `gsi1pk` and `gsi1sk`, which place it in the index `gsi1` that lists runs
newest first. Both are set when the run is created and written again unchanged by every move.
"""

import random
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, Event
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord, queue
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord, advance
from relay_store.claims import Claim, conflict_message
from relay_store.dynamo_items import (
    CURSOR_FIELDS,
    INDEX_NAME,
    INDEX_PARTITION,
    Item,
)
from relay_store.dynamo_items import claim_pk as _claim_pk
from relay_store.dynamo_items import dump as _dump
from relay_store.dynamo_items import event_item as _event_item
from relay_store.dynamo_items import n as _n
from relay_store.dynamo_items import names as _names
from relay_store.dynamo_items import record_item as _record_item
from relay_store.dynamo_items import record_sk as _record_sk
from relay_store.dynamo_items import require_fits as _require_fits
from relay_store.dynamo_items import run_pk as _run_pk
from relay_store.dynamo_items import s as _s
from relay_store.dynamo_items import token_of as _token_of
from relay_store.errors import (
    IdempotencyConflictError,
    InvalidCursorError,
    StoreError,
    StoreUnavailableError,
    UnknownRunError,
)
from relay_store.records import (
    RunPage,
    Submission,
    check_limit,
    decode_cursor,
    encode_cursor,
    sort_key_run_id,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef
else:
    DynamoDBClient = Any
    TransactWriteItemTypeDef = dict[str, Any]

_DEADLINE_SECONDS = 10.0
_UNKNOWN = "Unknown"
_PAUSE_CAP_SECONDS = 0.5
_NOT_THERE = "attribute_not_exists(#pk)"
_RETRY_CANCELLATIONS = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}
_RETRY_ERRORS = {
    "ThrottlingException",
    "ThrottlingError",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "TransactionInProgressException",
}


def create_table(client: DynamoDBClient, table_name: str) -> None:
    """Create the on-demand table keyed by `pk` and `sk`, with the run index, and wait for it."""
    client.create_table(
        TableName=table_name,
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "gsi1pk", "AttributeType": "S"},
            {"AttributeName": "gsi1sk", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": INDEX_NAME,
                "KeySchema": [
                    {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                    {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["record"]},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    client.get_waiter("table_exists").wait(TableName=table_name)


class DynamoRecords:
    """The record half of `LocalStore`, with the same method names and signatures.

    The client should carry short timeouts and few retries, for example
    `Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})`.
    One monotonic deadline of `deadline_seconds` bounds each public operation, its reads,
    its transactions, and their retries. `page_size` caps the items one query call returns.
    """

    def __init__(
        self,
        table_name: str,
        client: DynamoDBClient,
        *,
        page_size: int | None = None,
        deadline_seconds: float = _DEADLINE_SECONDS,
    ) -> None:
        self.table_name = table_name
        self.client = client
        self.page_size = page_size
        self.deadline_seconds = deadline_seconds

    def existing(self, key: str, content_sha256: str) -> RunRecord | None:
        """The run this key already queued, if it has one. The content must be the same."""
        deadline = self._deadline()
        claim = self._claim(key, deadline)
        if claim is None:
            return None
        self._require_same_content(claim, content_sha256, deadline)
        return self._run(claim.run_id, deadline) if self._written(claim, deadline) else None

    def by_key(self, key: str) -> RunRecord | None:
        """The run this key queued, whatever its content was, or None."""
        deadline = self._deadline()
        claim = self._claim(key, deadline)
        if claim is None or not self._written(claim, deadline):
            return None
        return self._run(claim.run_id, deadline)

    def submit(
        self, index: BundleIndex, manifest: RunManifest, key: str, actor: Actor, now: datetime
    ) -> Submission:
        """Queue a run from verified inputs. A key names one run for as long as the table lives."""
        deadline = self._deadline()
        content = index.content_sha256
        token = uuid4().hex
        held = self._claim(key, deadline)
        if held is None:
            wanted = Claim(key=key, content_sha256=content, run_id=str(uuid4()))
            queued = self._queued(wanted, index, manifest, actor, now)
            if self._create_run(wanted, queued, token, deadline):
                return Submission(run=self._run(wanted.run_id, deadline), created=True)
            held = self._claim(key, deadline)
            assert held is not None
            if self._token(_claim_pk(key), "CLAIM", deadline) == token:
                return Submission(run=self._run(wanted.run_id, deadline), created=True)
        self._require_same_content(held, content, deadline)
        queued = self._queued(held, index, manifest, actor, now)
        written = self._written(held, deadline)
        created = False if written else self._finish_run(held, queued, token, deadline)
        return Submission(run=self._run(held.run_id, deadline), created=created)

    def run(self, run_id: str) -> RunRecord:
        return self._run(run_id, self._deadline())

    def runs(self, limit: int = 50, before: str | None = None) -> RunPage:
        """Runs newest first by submission time, `limit` at a time, from the index.

        The index is eventually consistent, so a run submitted a moment ago may not be listed
        yet; `run` finds it by id.
        """
        check_limit(limit)
        deadline = self._deadline()
        start: Item | None = None
        if before is not None:
            position = decode_cursor(before, CURSOR_FIELDS)
            _require_run_position(position)
            start = {name: _s(value) for name, value in position.items()}
        found: list[Item] = []
        while len(found) <= limit:
            request: dict[str, Any] = {
                "TableName": self.table_name,
                "IndexName": INDEX_NAME,
                "KeyConditionExpression": "#p = :p",
                "ExpressionAttributeNames": {"#p": "gsi1pk"},
                "ExpressionAttributeValues": {":p": _s(INDEX_PARTITION)},
                "ScanIndexForward": False,
                "Limit": limit + 1 - len(found),
            }
            if start:
                request["ExclusiveStartKey"] = start
            response = self._read(deadline, lambda request=request: self.client.query(**request))  # type: ignore[misc]
            found.extend(response["Items"])
            start = response.get("LastEvaluatedKey")
            if not start:
                break
        page = found[:limit]
        cursor = None
        if len(found) > limit:
            cursor = encode_cursor({name: page[-1][name]["S"] for name in CURSOR_FIELDS})
        return RunPage(
            runs=tuple(RunRecord.model_validate_json(item["record"]["S"]) for item in page),
            next=cursor,
        )

    def events(self, run_id: str) -> tuple[Event, ...]:
        found = self._query(run_id, "EVENT#", self._deadline())
        return tuple(Event.model_validate_json(item["event"]["S"]) for item in found)

    def create(self, record: TaskRecord | AttemptRecord) -> None:
        """Write a new task or attempt record. One that exists already is an error.

        A write whose reply was lost is reported as a success when the stored item carries
        this call's token. If another caller writes the item before that read, the call
        fails instead, though its own write landed. A write is never applied twice.
        """
        deadline = self._deadline()
        sk = _record_sk(record)
        token = uuid4().hex
        item = _record_item(record, sk, token)
        writes = [self._run_exists(record.run_id), self._put(item, _NOT_THERE)]
        failed = self._transact(writes, deadline)
        if failed and self._token(_run_pk(record.run_id), sk, deadline) == token:
            return
        self._refuse(failed, record.run_id, sk)

    def advance[R: (RunRecord, TaskRecord, AttemptRecord)](
        self,
        record: R,
        target: RunState | TaskState | AttemptState,
        *,
        actor: Actor,
        at: datetime,
        rationale: str,
        evidence: tuple[str, ...] = (),
    ) -> R:
        """Move a record to a new state with its event, if nobody moved it since it was read.

        A move whose reply was lost is reported as a success when the stored record carries
        this call's token. If another caller writes the record before that read, the call
        fails instead, though its own move landed. A move is never applied twice.
        """
        deadline = self._deadline()
        pk, sk = _run_pk(record.run_id), _record_sk(record)
        token = uuid4().hex
        turn = 0
        moved: R | None = None
        while True:
            stored_item = self._get(pk, sk, deadline)
            if stored_item is None:
                raise StoreError(f"{record.run_id} has no record {sk}")
            if moved is not None and _token_of(stored_item) == token:
                return moved
            if moved is not None and time.monotonic() >= deadline:
                raise StoreUnavailableError(
                    f"{sk} of {record.run_id} could not be moved in time; it may have been written"
                )
            stored = type(record).model_validate_json(stored_item["record"]["S"])
            moved, event = advance(
                record,
                target,
                stored_version=stored.version,
                actor=actor,
                at=at,
                event_id=uuid4(),
                rationale=rationale,
                evidence=evidence,
            )
            run_item = (
                stored_item if isinstance(record, RunRecord) else self._get(pk, "RUN", deadline)
            )
            if run_item is None:
                raise UnknownRunError(f"no run {record.run_id}")
            seq = int(run_item["seq"]["N"])
            event_put = self._put(_event_item(event, seq), _NOT_THERE)
            moved_item = _record_item(moved, sk, token)
            if isinstance(moved, RunRecord):
                moved_item["seq"] = _n(seq + 1)
                condition = "#version = :version AND #seq = :seq"
                values = {":version": _n(record.version), ":seq": _n(seq)}
                writes = [self._put(moved_item, condition, values), event_put]
            else:
                bump: TransactWriteItemTypeDef = {
                    "Update": {
                        "TableName": self.table_name,
                        "Key": {"pk": _s(pk), "sk": _s("RUN")},
                        "UpdateExpression": "SET #seq = :next",
                        "ConditionExpression": "#seq = :seq",
                        "ExpressionAttributeNames": {"#seq": "seq"},
                        "ExpressionAttributeValues": {":next": _n(seq + 1), ":seq": _n(seq)},
                    }
                }
                moved_put = self._put(
                    moved_item, "#version = :version", {":version": _n(record.version)}
                )
                writes = [moved_put, bump, event_put]
            if not self._transact(writes, deadline):
                return moved
            _pause(turn)
            turn += 1

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]:
        found = self._query(run_id, "TASK#", self._deadline())
        return tuple(TaskRecord.model_validate_json(item["record"]["S"]) for item in found)

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]:
        found = self._query(run_id, f"ATTEMPT#{task_id}#", self._deadline())
        return tuple(AttemptRecord.model_validate_json(item["record"]["S"]) for item in found)

    def candidate(self, run_id: str) -> CandidateRecord | None:
        item = self._get(_run_pk(run_id), "CANDIDATE", self._deadline())
        return None if item is None else CandidateRecord.model_validate_json(item["record"]["S"])

    def save_candidate(self, record: CandidateRecord) -> None:
        deadline = self._deadline()
        item = {
            "pk": _s(_run_pk(record.run_id)),
            "sk": _s("CANDIDATE"),
            "record": _s(_dump(record)),
        }
        writes = [self._run_exists(record.run_id), self._put(item)]
        turn = 0
        while True:
            failed = self._transact(writes, deadline)
            if _UNKNOWN not in failed:
                break
            if time.monotonic() >= deadline:
                raise StoreUnavailableError(
                    f"the candidate of {record.run_id} may have been written"
                )
            _pause(turn)
            turn += 1
        self._refuse(failed, record.run_id, "CANDIDATE")

    def _deadline(self) -> float:
        return time.monotonic() + self.deadline_seconds

    def _refuse(self, failed: tuple[str, ...], run_id: str, sk: str) -> None:
        if failed and failed[0] == "ConditionalCheckFailed":
            raise UnknownRunError(f"no run {run_id}")
        if _UNKNOWN in failed:
            raise StoreUnavailableError(
                f"{sk} of {run_id} was not confirmed; it may have been written"
            )
        if failed:
            raise StoreError(f"{run_id} already has a record {sk}")

    def _put(
        self, item: Item, condition: str | None = None, values: Item | None = None
    ) -> TransactWriteItemTypeDef:
        _require_fits(item)
        put: dict[str, Any] = {"TableName": self.table_name, "Item": item}
        if condition:
            put["ConditionExpression"] = condition
            put["ExpressionAttributeNames"] = _names(condition)
        if values:
            put["ExpressionAttributeValues"] = values
        return {"Put": put}  # type: ignore[typeddict-item]

    def _run_exists(self, run_id: str) -> TransactWriteItemTypeDef:
        return self._exists(_run_pk(run_id), "RUN")

    def _exists(self, pk: str, sk: str) -> TransactWriteItemTypeDef:
        return {
            "ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"pk": _s(pk), "sk": _s(sk)},
                "ConditionExpression": "attribute_exists(#pk)",
                "ExpressionAttributeNames": {"#pk": "pk"},
            }
        }

    def _transact(self, writes: list[TransactWriteItemTypeDef], deadline: float) -> tuple[str, ...]:
        """Write all or nothing. Returns each item's cancellation code, empty on success.

        Contention and throttling are retried with backoff until the deadline. A refused
        condition is returned. A reply that never came, or a deadline that ran out, returns
        the code `Unknown`, because the write may have landed. Anything else is a `StoreError`.
        """
        turn = 0
        while True:
            try:
                self.client.transact_write_items(TransactItems=writes)
            except BotoCoreError:
                return (_UNKNOWN,)
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code == "TransactionCanceledException":
                    codes = tuple(
                        reason.get("Code", "None")
                        for reason in error.response.get("CancellationReasons", [])
                    )
                    if "ConditionalCheckFailed" in codes:
                        return codes
                    if not set(codes) <= _RETRY_CANCELLATIONS | {"None"}:
                        raise StoreError(f"the table cancelled a transaction: {codes}") from error
                elif code not in _RETRY_ERRORS:
                    message = error.response["Error"].get("Message", "")
                    raise StoreError(
                        f"the table refused a transaction: {code} {message}"
                    ) from error
            else:
                return ()
            if time.monotonic() >= deadline:
                return (_UNKNOWN,)
            _pause(turn)
            turn += 1

    def _read[T](self, deadline: float, call: Callable[[], T]) -> T:
        """Run one read, retrying throttling until the deadline. Failures are `StoreError`."""
        turn = 0
        while True:
            try:
                return call()
            except BotoCoreError as error:
                raise StoreUnavailableError(f"the table could not be read: {error}") from error
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code not in _RETRY_ERRORS:
                    message = error.response["Error"].get("Message", "")
                    raise StoreError(f"the table could not be read: {code} {message}") from error
            if time.monotonic() >= deadline:
                raise StoreUnavailableError("the table kept throttling a read")
            _pause(turn)
            turn += 1

    def _get(self, pk: str, sk: str, deadline: float) -> Item | None:
        def call() -> Item | None:
            response = self.client.get_item(
                TableName=self.table_name, Key={"pk": _s(pk), "sk": _s(sk)}, ConsistentRead=True
            )
            return response.get("Item")

        return self._read(deadline, call)

    def _run(self, run_id: str, deadline: float) -> RunRecord:
        item = self._get(_run_pk(run_id), "RUN", deadline)
        if item is None:
            raise UnknownRunError(f"no run {run_id}")
        return RunRecord.model_validate_json(item["record"]["S"])

    def _query(self, run_id: str, prefix: str, deadline: float) -> Iterator[Item]:
        if self._get(_run_pk(run_id), "RUN", deadline) is None:
            raise UnknownRunError(f"no run {run_id}")
        start: Item | None = None
        while True:
            page: dict[str, Any] = {
                "TableName": self.table_name,
                "ConsistentRead": True,
                "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
                "ExpressionAttributeNames": {"#pk": "pk", "#sk": "sk"},
                "ExpressionAttributeValues": {":pk": _s(_run_pk(run_id)), ":prefix": _s(prefix)},
            }
            if self.page_size:
                page["Limit"] = self.page_size
            if start:
                page["ExclusiveStartKey"] = start
            response = self._read(deadline, lambda page=page: self.client.query(**page))  # type: ignore[misc]
            yield from response["Items"]
            start = response.get("LastEvaluatedKey")
            if not start:
                return

    def _claim(self, key: str, deadline: float) -> Claim | None:
        item = self._get(_claim_pk(key), "CLAIM", deadline)
        return None if item is None else Claim.model_validate_json(item["claim"]["S"])

    def _token(self, pk: str, sk: str, deadline: float) -> str | None:
        item = self._get(pk, sk, deadline)
        return None if item is None else _token_of(item)

    def _written(self, claim: Claim, deadline: float) -> bool:
        return self._get(_run_pk(claim.run_id), "RUN", deadline) is not None

    def _require_same_content(self, claim: Claim, content_sha256: str, deadline: float) -> None:
        if claim.content_sha256 != content_sha256:
            written = self._written(claim, deadline)
            raise IdempotencyConflictError(conflict_message(claim, written))

    def _queued(
        self, claim: Claim, index: BundleIndex, manifest: RunManifest, actor: Actor, at: datetime
    ) -> tuple[RunRecord, Event]:
        return queue(
            manifest,
            index,
            run_id=claim.run_id,
            idempotency_key=claim.key,
            actor=actor,
            at=at,
            event_id=uuid4(),
        )

    def _create_run(
        self, claim: Claim, queued: tuple[RunRecord, Event], token: str, deadline: float
    ) -> bool:
        """Take the key and write its run in one transaction. False if the key is taken."""
        claim_item = {
            "pk": _s(_claim_pk(claim.key)),
            "sk": _s("CLAIM"),
            "claim": _s(_dump(claim)),
            "token": _s(token),
        }
        writes = [self._put(claim_item, _NOT_THERE), *self._run_writes(*queued, token)]
        failed = self._transact(writes, deadline)
        if _UNKNOWN in failed:
            if self._token(_claim_pk(claim.key), "CLAIM", deadline) == token:
                return True
            raise StoreUnavailableError(
                f"run {claim.run_id} was not confirmed; it may have been written"
            )
        if failed and failed[0] != "ConditionalCheckFailed":
            raise StoreError(f"{claim.run_id} could not be written: {failed}")
        return not failed

    def _finish_run(
        self, claim: Claim, queued: tuple[RunRecord, Event], token: str, deadline: float
    ) -> bool:
        """Write the run a claim was taken for. False if it was written meanwhile."""
        holds = self._exists(_claim_pk(claim.key), "CLAIM")
        failed = self._transact([holds, *self._run_writes(*queued, token)], deadline)
        if not failed or self._token(_run_pk(claim.run_id), "RUN", deadline) == token:
            return True
        if _UNKNOWN in failed:
            raise StoreUnavailableError(
                f"run {claim.run_id} was not confirmed; it may have been written"
            )
        return False

    def _run_writes(
        self, record: RunRecord, event: Event, token: str
    ) -> list[TransactWriteItemTypeDef]:
        item = _record_item(record, "RUN", token)
        item["seq"] = _n(1)
        return [self._put(item, _NOT_THERE), self._put(_event_item(event, 0), _NOT_THERE)]


def _require_run_position(position: dict[str, str]) -> None:
    run_id = position["pk"].removeprefix("RUN#")
    valid = (
        position["gsi1pk"] == INDEX_PARTITION
        and position["pk"].startswith("RUN#")
        and position["sk"] == "RUN"
        and sort_key_run_id(position["gsi1sk"]) == run_id
    )
    if not valid:
        raise InvalidCursorError("the cursor is not one this store gave out")


def _pause(turn: int) -> None:
    time.sleep(random.uniform(0, min(_PAUSE_CAP_SECONDS, 0.02 * 2**turn)))

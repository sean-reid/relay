"""Run, task, attempt, candidate, summary, and event records in one DynamoDB table.

Keys, all strings in `pk` and `sk`:

    RUN#<run id>      RUN, TASK#<task>, ATTEMPT#<task>#<number>, CANDIDATE, PUBLISH, SUMMARY,
                      ADVICE, QUESTION#<id>, HINT#<id>, LIVE#<task>, EVENT#<sequence>
    KEY#<sha256 key>  CLAIM

The RUN item also holds `gsi1pk` and `gsi1sk`, which place it in the index `gsi1` that lists runs
newest first. Both are set when the run is created and written again unchanged by every move.
A pending question holds them too, under `gsi1pk` `QUESTIONS`, until it is answered.
"""

import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from relay_domain.advice import AdviceRecord
from relay_domain.breaker import BreakerRecord
from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, Event
from relay_domain.hints import Hint
from relay_domain.manifest import RunManifest
from relay_domain.progress import LiveStatus
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Question
from relay_domain.runs import RunRecord, queue
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord, advance
from relay_store import (
    dynamo_advice,
    dynamo_asks,
    dynamo_breaker,
    dynamo_hints,
    dynamo_listing,
    dynamo_live,
    dynamo_questions,
    dynamo_requests,
    dynamo_summary,
)
from relay_store.budget import clip
from relay_store.claims import Claim, conflict_message
from relay_store.dynamo_io import (
    NOT_THERE,
    UNKNOWN,
    exists_write,
    pause,
    put_write,
    read,
    transact,
)
from relay_store.dynamo_items import (
    INDEX_NAME,
    Item,
)
from relay_store.dynamo_items import claim_pk as _claim_pk
from relay_store.dynamo_items import dump as _dump
from relay_store.dynamo_items import event_item as _event_item
from relay_store.dynamo_items import n as _n
from relay_store.dynamo_items import record_item as _record_item
from relay_store.dynamo_items import record_sk as _record_sk
from relay_store.dynamo_items import run_pk as _run_pk
from relay_store.dynamo_items import s as _s
from relay_store.dynamo_items import token_of as _token_of
from relay_store.errors import (
    IdempotencyConflictError,
    StoreError,
    StoreUnavailableError,
    UnknownRunError,
)
from relay_store.loading import load_record
from relay_store.publish_requests import Requested
from relay_store.records import (
    QuestionPage,
    RunPage,
    Submission,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef
else:
    DynamoDBClient = Any
    TransactWriteItemTypeDef = dict[str, Any]

_DEADLINE_SECONDS = 10.0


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
        return dynamo_listing.runs(self, limit, before)

    def runs_by_id(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        return dynamo_listing.by_id(self, run_ids)

    def events(self, run_id: str) -> tuple[Event, ...]:
        found = self._query(run_id, "EVENT#", self._deadline())
        return tuple(load_record(Event, item["event"]["S"], "an event") for item in found)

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
        writes = [self._run_exists(record.run_id), self._put(item, NOT_THERE)]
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
                stored=stored,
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
            event_put = self._put(_event_item(event, seq), NOT_THERE)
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
            pause(turn)
            turn += 1

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]:
        found = self._query(run_id, "TASK#", self._deadline())
        return tuple(
            load_record(TaskRecord, item["record"]["S"], "a task record") for item in found
        )

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]:
        found = self._query(run_id, f"ATTEMPT#{task_id}#", self._deadline())
        return tuple(
            load_record(AttemptRecord, item["record"]["S"], "an attempt record") for item in found
        )

    def attempts_by_task(
        self, run_id: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[AttemptRecord, ...]]:
        if not task_ids:
            return {}
        wanted = set(task_ids)
        found: dict[str, list[AttemptRecord]] = {task_id: [] for task_id in wanted}
        for item in self._query(run_id, "ATTEMPT#", self._deadline()):
            task_id = item["sk"]["S"].split("#")[1]
            if task_id in wanted:
                found[task_id].append(
                    load_record(AttemptRecord, item["record"]["S"], "an attempt record")
                )
        return {task_id: tuple(found[task_id]) for task_id in task_ids}

    def candidate(self, run_id: str) -> CandidateRecord | None:
        item = self._get(_run_pk(run_id), "CANDIDATE", self._deadline())
        if item is None:
            return None
        return load_record(CandidateRecord, item["record"]["S"], "a candidate record")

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
            if UNKNOWN not in failed:
                break
            if time.monotonic() >= deadline:
                raise StoreUnavailableError(
                    f"the candidate of {record.run_id} may have been written"
                )
            pause(turn)
            turn += 1
        self._refuse(failed, record.run_id, "CANDIDATE")

    def request_publish(self, run: RunRecord, actor: Actor, at: datetime) -> Requested:
        return dynamo_requests.request(self, run, actor, at)

    def publish_request(self, run_id: str) -> PublishRequest | None:
        deadline = self._deadline()
        self._run(run_id, deadline)
        return dynamo_requests.get(self, run_id, deadline)

    def fail_publish(self, request: PublishRequest, problem: str, at: datetime) -> PublishRequest:
        return dynamo_requests.fail(self, request, problem, at)

    def ask(self, questions: Sequence[Question]) -> None:
        dynamo_questions.ask(self, questions)

    def question(self, run_id: str, question_id: str) -> Question | None:
        return dynamo_questions.get(self, run_id, question_id, self._deadline())

    def questions(self, run_id: str) -> tuple[Question, ...]:
        return dynamo_questions.listing(self, run_id)

    def give_hint(self, hint: Hint) -> None:
        dynamo_hints.give(self, hint)

    def hints(self, run_id: str) -> tuple[Hint, ...]:
        return dynamo_hints.listing(self, run_id)

    def deliver_hint(self, hint: Hint, attempt_id: str, at: datetime) -> Hint | None:
        return dynamo_hints.deliver(self, hint, attempt_id, at)

    def damaged_questions(self, run_id: str) -> tuple[str, ...]:
        return dynamo_questions.scan(self, run_id)[1]

    def pending_questions(self, limit: int = 50, before: str | None = None) -> QuestionPage:
        return dynamo_questions.pending(self, limit, before)

    def answer_question(
        self, question: Question, answer: str, actor: Actor, at: datetime
    ) -> Question:
        return dynamo_questions.answer(self, question, answer, actor, at)

    def save_live(self, status: LiveStatus) -> None:
        dynamo_live.save(self, status)

    def live(self, run_id: str) -> tuple[LiveStatus, ...]:
        return self.hints_and_live(run_id)[1]

    def hints_and_live(self, run_id: str) -> tuple[tuple[Hint, ...], tuple[LiveStatus, ...]]:
        return dynamo_live.with_hints(self, run_id)

    def live_under_way(self, run_ids: Sequence[str]) -> dict[str, tuple[LiveStatus, ...]]:
        return dynamo_live.under_way(self, run_ids)

    def save_advice(self, advice: AdviceRecord) -> bool:
        return dynamo_advice.save(self, advice)

    def advice(self, run_id: str) -> AdviceRecord | None:
        return dynamo_advice.get(self, run_id)

    def save_breaker(self, record: BreakerRecord) -> bool:
        return dynamo_breaker.save(self, record)

    def breaker(self, run_id: str) -> BreakerRecord | None:
        return dynamo_breaker.get(self, run_id)

    def take_ask(self, owner: str, day: str, limit: int) -> int | None:
        return dynamo_asks.take(self, owner, day, limit)

    def add_ask_cost(self, owner: str, day: str, cost_nanos: int) -> None:
        dynamo_asks.add_cost(self, owner, day, cost_nanos)

    def save_summary(self, summary: RunSummary) -> None:
        dynamo_summary.save(self.client, self.table_name, summary, self._deadline())

    def summaries(self, run_ids: Sequence[str]) -> dict[str, RunSummary]:
        return dynamo_summary.load(self.client, self.table_name, run_ids, self._deadline())

    def _deadline(self) -> float:
        return clip(time.monotonic() + self.deadline_seconds)

    def _refuse(self, failed: tuple[str, ...], run_id: str, sk: str) -> None:
        if failed and failed[0] == "ConditionalCheckFailed":
            raise UnknownRunError(f"no run {run_id}")
        if UNKNOWN in failed:
            raise StoreUnavailableError(
                f"{sk} of {run_id} was not confirmed; it may have been written"
            )
        if failed:
            raise StoreError(f"{run_id} already has a record {sk}")

    def _put(
        self, item: Item, condition: str | None = None, values: Item | None = None
    ) -> TransactWriteItemTypeDef:
        return put_write(self.table_name, item, condition, values)

    def _run_exists(self, run_id: str) -> TransactWriteItemTypeDef:
        return exists_write(self.table_name, _run_pk(run_id), "RUN")

    def _exists(self, pk: str, sk: str) -> TransactWriteItemTypeDef:
        return exists_write(self.table_name, pk, sk)

    def _transact(self, writes: list[TransactWriteItemTypeDef], deadline: float) -> tuple[str, ...]:
        return transact(self.client, writes, deadline)

    def _get(self, pk: str, sk: str, deadline: float) -> Item | None:
        def call() -> Item | None:
            response = self.client.get_item(
                TableName=self.table_name, Key={"pk": _s(pk), "sk": _s(sk)}, ConsistentRead=True
            )
            return response.get("Item")

        return read(deadline, call)

    def _run(self, run_id: str, deadline: float) -> RunRecord:
        item = self._get(_run_pk(run_id), "RUN", deadline)
        if item is None:
            raise UnknownRunError(f"no run {run_id}")
        return load_record(RunRecord, item["record"]["S"], f"the record of run {run_id}")

    def _query(
        self,
        run_id: str,
        prefix: str,
        deadline: float,
        *,
        through: str | None = None,
        known: bool = False,
    ) -> Iterator[Item]:
        """The run's items whose sort key starts with `prefix`. With `through`, every item from
        `prefix` to the last that starts with `through`. A run the caller has not `known` to exist
        is read first."""
        if not known and self._get(_run_pk(run_id), "RUN", deadline) is None:
            raise UnknownRunError(f"no run {run_id}")
        matching, values = "begins_with(#sk, :prefix)", {":prefix": _s(prefix)}
        if through is not None:
            matching = "#sk BETWEEN :prefix AND :through"
            values[":through"] = _s(f"{through}\uffff")
        start: Item | None = None
        while True:
            page: dict[str, Any] = {
                "TableName": self.table_name,
                "ConsistentRead": True,
                "KeyConditionExpression": f"#pk = :pk AND {matching}",
                "ExpressionAttributeNames": {"#pk": "pk", "#sk": "sk"},
                "ExpressionAttributeValues": {":pk": _s(_run_pk(run_id)), **values},
            }
            if self.page_size:
                page["Limit"] = self.page_size
            if start:
                page["ExclusiveStartKey"] = start
            response = read(deadline, lambda page=page: self.client.query(**page))  # type: ignore[misc]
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
        writes = [self._put(claim_item, NOT_THERE), *self._run_writes(*queued, token)]
        failed = self._transact(writes, deadline)
        if UNKNOWN in failed:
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
        if UNKNOWN in failed:
            raise StoreUnavailableError(
                f"run {claim.run_id} was not confirmed; it may have been written"
            )
        return False

    def _run_writes(
        self, record: RunRecord, event: Event, token: str
    ) -> list[TransactWriteItemTypeDef]:
        item = _record_item(record, "RUN", token)
        item["seq"] = _n(1)
        return [self._put(item, NOT_THERE), self._put(_event_item(event, 0), NOT_THERE)]

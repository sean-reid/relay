"""The DynamoDB record store, against a real DynamoDB Local. Needs RELAY_DYNAMODB_ENDPOINT."""

import hashlib
import json
import re
import socket
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ReadTimeoutError
from pydantic import ValidationError

from bundle_fixture import COMMIT, Bundle
from records_fixture import CONTROLLER, OWNER, T0, make_attempt, make_task, move
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.bundle import BundleIndex
from relay_domain.events import IllegalTransitionError, StaleVersionError
from relay_domain.leases import Lease
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.results import Artifact, ClaimedCheck, ResultStatus, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import CandidateRecord, CheckRecord, Integration, TaskRecord
from relay_store.claims import Claim
from relay_store.dynamo import DynamoRecords
from relay_store.errors import IdempotencyConflictError, StoreError, UnknownRunError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

ABSENT = "11111111-2222-4333-8444-555555555555"
KEY_WORDS = {"pk", "sk", "version", "seq", "state", "record", "token"}


def _inputs(bundle: Bundle) -> tuple[BundleIndex, RunManifest]:
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    return bundle.index(), manifest


def _race(count: int, work: Callable[[int], Any]) -> list[Any]:
    """Run `work(i)` on `count` threads released together; return each result or exception."""
    start = threading.Barrier(count)
    results: list[Any] = [None] * count

    def go(index: int) -> None:
        start.wait()
        try:
            results[index] = work(index)
        except Exception as error:
            results[index] = error

    threads = [threading.Thread(target=go, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _sort_keys(store: DynamoRecords, run_id: str, prefix: str = "") -> list[str]:
    condition = "pk = :pk AND begins_with(sk, :prefix)" if prefix else "pk = :pk"
    values = {":pk": {"S": f"RUN#{run_id}"}, ":prefix": {"S": prefix}}
    if not prefix:
        del values[":prefix"]
    response = store.client.query(
        TableName=store.table_name,
        ConsistentRead=True,
        KeyConditionExpression=condition,
        ExpressionAttributeValues=values,
    )
    return [item["sk"]["S"] for item in response["Items"]]


def _item(store: DynamoRecords, pk: str, sk: str) -> dict[str, Any] | None:
    response = store.client.get_item(
        TableName=store.table_name, Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True
    )
    return response.get("Item")


def _plant_claim(store: DynamoRecords, claim: Claim) -> None:
    digest = hashlib.sha256(claim.key.encode()).hexdigest()
    store.client.put_item(
        TableName=store.table_name,
        Item={
            "pk": {"S": f"KEY#{digest}"},
            "sk": {"S": "CLAIM"},
            "claim": {"S": claim.model_dump_json()},
        },
    )


def _count_queries(client: "DynamoDBClient") -> list[int]:
    calls: list[int] = []
    client.meta.events.register("before-call.dynamodb.Query", lambda **_: calls.append(1))
    return calls


def _lose_the_reply(client: "DynamoDBClient") -> None:
    """Make the client resend every transaction, as if the reply never arrived.

    The resend carries a new request token, so the table treats it as a second write.
    """
    sent: list[int] = []

    def retry(attempts: int, **_: Any) -> Any:
        return 0 if attempts == 1 else None

    def resend(request: Any, **_: Any) -> None:
        sent.append(1)
        if sent[-1] and len(sent) % 2 == 0:
            body = json.loads(request.body)
            body["ClientRequestToken"] = uuid.uuid4().hex
            request.body = json.dumps(body).encode()
            request.headers["Content-Length"] = str(len(request.body))

    client.meta.events.register_first("needs-retry.dynamodb.TransactWriteItems", retry)
    client.meta.events.register("before-send.dynamodb.TransactWriteItems", resend)


def _write_between(client: "DynamoDBClient", rival: Callable[[], None]) -> None:
    """Run `rival` once, after a resent write failed and before the next read."""
    sent: list[int] = []
    fired: list[int] = []

    def count(**_: Any) -> None:
        sent.append(1)

    def before_read(**_: Any) -> None:
        if len(sent) >= 2 and not fired:
            fired.append(1)
            rival()

    client.meta.events.register("before-send.dynamodb.TransactWriteItems", count)
    client.meta.events.register("before-call.dynamodb.GetItem", before_read)


def _time_out_after_commit(client: "DynamoDBClient") -> None:
    """Raise a read timeout from the first transaction after the table has applied it."""
    raised: list[int] = []

    def timeout(**_: Any) -> None:
        if not raised:
            raised.append(1)
            raise ReadTimeoutError(endpoint_url="http://localhost")

    client.meta.events.register("after-call.dynamodb.TransactWriteItems", timeout)


@pytest.fixture
def silent_client() -> Iterator["DynamoDBClient"]:
    """A client for a socket that accepts connections and never answers."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        session = boto3.session.Session(
            aws_access_key_id="fakeaccesskey",
            aws_secret_access_key="fakesecretkey",
            region_name="us-east-1",
        )
        config = Config(connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 1})
        port = server.getsockname()[1]
        yield session.client("dynamodb", endpoint_url=f"http://127.0.0.1:{port}", config=config)


def _answer_transactions(client: "DynamoDBClient", answers: list[dict[str, Any]]) -> list[int]:
    """Answer the next transactions with these errors instead of sending them."""
    calls: list[int] = []

    def answer(**_: Any) -> Any:
        calls.append(1)
        if len(calls) <= len(answers):
            error = {"ResponseMetadata": {}, **answers[len(calls) - 1]}
            return SimpleNamespace(status_code=400, headers={}, content=b""), error
        return None

    client.meta.events.register_first("before-call.dynamodb.TransactWriteItems", answer)
    return calls


def _no_bare_names(params: dict[str, Any]) -> list[str]:
    expressions = [
        value
        for key, value in params.items()
        if key.endswith("Expression") and isinstance(value, str)
    ]
    words = [re.sub(r"[#:]\w+", "", expression) for expression in expressions]
    return [word for text in words for word in re.findall(r"\w+", text) if word in KEY_WORDS]


@pytest.fixture
def run_id(dynamo: DynamoRecords, bundle: Bundle) -> str:
    index, manifest = _inputs(bundle)
    return dynamo.submit(index, manifest, "key-1", OWNER, T0).run.run_id


def test_the_client_is_bound_to_the_local_endpoint(
    dynamodb: "DynamoDBClient", dynamodb_endpoint: str
) -> None:
    assert dynamodb.meta.endpoint_url == dynamodb_endpoint
    credentials = dynamodb._request_signer._credentials  # type: ignore[attr-defined]
    assert credentials.access_key == "fakeaccesskey"


def test_the_table_has_the_keys_the_infrastructure_declares(
    dynamodb: "DynamoDBClient", table: str
) -> None:
    description = dynamodb.describe_table(TableName=table)["Table"]
    assert description["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert sorted(item["AttributeName"] for item in description["AttributeDefinitions"]) == [
        "gsi1pk",
        "gsi1sk",
        "pk",
        "sk",
    ]
    assert description["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"
    (index,) = description["GlobalSecondaryIndexes"]
    assert index["IndexName"] == "gsi1"
    assert index["KeySchema"] == [
        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
    ]
    assert index["Projection"] == {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["record"]}
    assert "LocalSecondaryIndexes" not in description


def test_submitting_queues_a_run_with_its_event(dynamo: DynamoRecords, bundle: Bundle) -> None:
    index, manifest = _inputs(bundle)
    submission = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    run = submission.run
    assert submission.created
    assert (run.state, run.version) == (RunState.QUEUED, 1)
    assert (run.input_revision, run.source_commit) == (index.content_sha256, COMMIT)
    assert run.deadline_at == T0 + timedelta(hours=72)
    assert dynamo.run(run.run_id) == run

    (event,) = dynamo.events(run.run_id)
    assert (event.run_id, event.actor) == (run.run_id, OWNER)
    assert (event.prior_state, event.new_state, event.new_version) == ("ready", "queued", 1)
    assert event.input_revision == index.content_sha256
    assert _sort_keys(dynamo, run.run_id) == ["EVENT#0000000000", "RUN"]


def test_the_same_key_returns_the_same_run(dynamo: DynamoRecords, bundle: Bundle) -> None:
    index, manifest = _inputs(bundle)
    first = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    again = dynamo.submit(index, manifest, "key-1", OWNER, T0 + timedelta(hours=1))
    assert not again.created
    assert again.run == first.run
    assert dynamo.existing("key-1", index.content_sha256) == first.run
    assert dynamo.existing("key-2", index.content_sha256) is None
    assert len(dynamo.events(first.run.run_id)) == 1


def test_a_new_key_queues_the_same_content_again(dynamo: DynamoRecords, bundle: Bundle) -> None:
    index, manifest = _inputs(bundle)
    first = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    second = dynamo.submit(index, manifest, "key-2", OWNER, T0)
    assert second.created
    assert second.run.run_id != first.run.run_id
    assert second.run.input_revision == first.run.input_revision


def test_a_key_reused_for_different_content_is_a_conflict(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    index, manifest = _inputs(bundle)
    first = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    bundle.files["brief.md"] += b"\nOne more requirement.\n"
    changed = bundle.index()
    assert changed.content_sha256 != index.content_sha256
    with pytest.raises(IdempotencyConflictError, match=first.run.run_id):
        dynamo.submit(changed, manifest, "key-1", OWNER, T0)
    with pytest.raises(IdempotencyConflictError):
        dynamo.existing("key-1", changed.content_sha256)
    assert dynamo.run(first.run.run_id) == first.run


def test_a_claim_left_without_its_run_is_completed_by_the_retry(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    index, manifest = _inputs(bundle)
    claim = Claim(key="key-1", content_sha256=index.content_sha256, run_id=ABSENT)
    _plant_claim(dynamo, claim)
    assert dynamo.existing("key-1", index.content_sha256) is None
    submission = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    assert submission.created
    assert submission.run.run_id == ABSENT
    assert len(dynamo.events(ABSENT)) == 1


def test_a_claim_left_without_its_run_refuses_other_content(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    index, manifest = _inputs(bundle)
    _plant_claim(dynamo, Claim(key="key-1", content_sha256="b" * 64, run_id=ABSENT))
    with pytest.raises(IdempotencyConflictError, match="a submission that did not finish"):
        dynamo.submit(index, manifest, "key-1", OWNER, T0)
    with pytest.raises(UnknownRunError):
        dynamo.run(ABSENT)


def test_a_key_is_claimed_under_the_hash_of_its_text(dynamo: DynamoRecords, bundle: Bundle) -> None:
    index, manifest = _inputs(bundle)
    run = dynamo.submit(index, manifest, "key-1", OWNER, T0).run
    digest = hashlib.sha256(b"key-1").hexdigest()
    item = _item(dynamo, f"KEY#{digest}", "CLAIM")
    assert item is not None
    assert set(item) == {"pk", "sk", "claim", "token"}
    claim = Claim.model_validate_json(item["claim"]["S"])
    assert (claim.run_id, claim.content_sha256) == (run.run_id, index.content_sha256)


@pytest.mark.parametrize("key", ["", "two words", "x" * 256])
def test_a_malformed_key_is_refused_before_anything_is_written(
    dynamo: DynamoRecords, bundle: Bundle, key: str
) -> None:
    index, manifest = _inputs(bundle)
    with pytest.raises(ValidationError):
        dynamo.submit(index, manifest, key, OWNER, T0)
    assert dynamo.client.scan(TableName=dynamo.table_name, ConsistentRead=True)["Count"] == 0


def test_a_run_that_cannot_be_written_leaves_no_claim(
    dynamo: DynamoRecords, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, manifest = _inputs(bundle)
    monkeypatch.setattr("relay_store.dynamo.uuid4", lambda: uuid.UUID(ABSENT))
    dynamo.client.put_item(
        TableName=dynamo.table_name,
        Item={"pk": {"S": f"RUN#{ABSENT}"}, "sk": {"S": "RUN"}, "record": {"S": "{}"}},
    )
    with pytest.raises(StoreError):
        dynamo.submit(index, manifest, "key-1", OWNER, T0)
    assert _item(dynamo, f"KEY#{hashlib.sha256(b'key-1').hexdigest()}", "CLAIM") is None
    assert _sort_keys(dynamo, ABSENT) == ["RUN"]


@pytest.mark.parametrize("reference", ["", "abc", "../inputs", "0000000000", ABSENT])
def test_an_unknown_run_is_an_error(dynamo: DynamoRecords, run_id: str, reference: str) -> None:
    with pytest.raises(UnknownRunError):
        dynamo.run(reference)
    with pytest.raises(UnknownRunError):
        dynamo.events(reference)
    with pytest.raises(UnknownRunError):
        dynamo.tasks(reference)
    with pytest.raises(UnknownRunError):
        dynamo.attempts(reference, "rust-implementation")


def test_a_run_is_found_by_its_whole_id_only(dynamo: DynamoRecords, run_id: str) -> None:
    with pytest.raises(UnknownRunError):
        dynamo.run(run_id[:8])


def test_a_record_for_an_unknown_run_is_refused(dynamo: DynamoRecords, run_id: str) -> None:
    task = make_task(dynamo, run_id)
    elsewhere = task.model_copy(update={"run_id": ABSENT})
    with pytest.raises(UnknownRunError):
        dynamo.create(elsewhere)
    with pytest.raises(UnknownRunError):
        dynamo.save_candidate(
            CandidateRecord(schema_version="1.0", run_id=ABSENT, base_commit=COMMIT, head=COMMIT)
        )
    assert _sort_keys(dynamo, ABSENT) == []


def test_records_are_stored_under_the_agreed_keys(dynamo: DynamoRecords, run_id: str) -> None:
    task = make_task(dynamo, run_id)
    make_attempt(dynamo, task, 7)
    dynamo.save_candidate(
        CandidateRecord(schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT)
    )
    assert _sort_keys(dynamo, run_id) == [
        "ATTEMPT#rust-implementation#000007",
        "CANDIDATE",
        "EVENT#0000000000",
        "RUN",
        f"TASK#{task.task_id}",
    ]


def test_records_are_stored_as_json_with_version_and_state_beside_them(
    dynamo: DynamoRecords, run_id: str
) -> None:
    task = move(dynamo, make_task(dynamo, run_id), TaskState.READY)
    item = _item(dynamo, f"RUN#{run_id}", f"TASK#{task.task_id}")
    assert item is not None
    assert set(item) == {"pk", "sk", "record", "version", "state", "token"}
    assert item["record"]["S"] == task.model_dump_json()
    assert (item["version"]["N"], item["state"]["S"]) == ("1", "ready")


def test_every_field_of_every_record_comes_back(dynamo: DynamoRecords, run_id: str) -> None:
    check = CheckRecord(
        check_id="unit-tests",
        version=2,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.PASSED,
        commit=COMMIT,
        argv=("pytest", "-q"),
        exit_status=0,
        detail="38 passed",
        output="evidence/unit-tests.txt",
        output_sha256="c" * 64,
    )
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="Implemented the iterator.",
        candidate_commit="2" * 40,
        artifacts=(Artifact(path="docs/notes.md", sha256="d" * 64, description="notes"),),
        checks_claimed=(ClaimedCheck(check_id="unit-tests", outcome=CheckOutcome.PASSED),),
        uncertainties=("the cache bound",),
        proposed_decisions=(),
        next_context="start with the tests",
    )
    task = make_task(dynamo, run_id).model_copy(
        update={
            "attempts": 2,
            "semantic_attempts": 1,
            "infrastructure_retries": 1,
            "lease": Lease(holder="worker-1", fencing_token=3, expires_at=T0 + timedelta(hours=1)),
            "accepted_commit": "2" * 40,
            "blocker": "waiting on the owner",
        }
    )
    dynamo.create(task.model_copy(update={"task_id": "full-task"}))
    full_task = move(dynamo, task.model_copy(update={"task_id": "full-task"}), TaskState.READY)
    assert dynamo.tasks(run_id)[0] == full_task
    assert full_task.lease == task.lease

    attempt = make_attempt(dynamo, task, 1).model_copy(
        update={
            "result": result,
            "checks": (check,),
            "failure_category": FailureCategory.SEMANTIC,
            "detail": "the proof did not close",
        }
    )
    moved = move(dynamo, attempt, AttemptState.RUNNING)
    assert dynamo.attempts(run_id, task.task_id) == (moved,)
    assert moved.result == result
    assert moved.checks == (check,)

    candidate = CandidateRecord(
        schema_version="1.0",
        run_id=run_id,
        base_commit=COMMIT,
        head="3" * 40,
        integrated=(
            Integration(
                task_id="full-task", attempt_id="a-1", candidate_commit="2" * 40, head="3" * 40
            ),
        ),
        checks=(check,),
    )
    dynamo.save_candidate(candidate)
    assert dynamo.candidate(run_id) == candidate


def test_a_move_that_cannot_write_its_event_changes_nothing(
    dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    dynamo = DynamoRecords(table, dynamodb, deadline_seconds=1)
    task = make_task(dynamo, run_id)
    dynamo.client.put_item(
        TableName=dynamo.table_name,
        Item={"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "EVENT#0000000001"}, "event": {"S": "{}"}},
    )
    with pytest.raises(StoreError, match="may have been written"):
        move(dynamo, task, TaskState.READY)
    assert dynamo.tasks(run_id) == (task,)
    run = _item(dynamo, f"RUN#{run_id}", "RUN")
    assert run is not None
    assert run["seq"]["N"] == "1"


def test_a_stale_or_illegal_move_changes_nothing(dynamo: DynamoRecords, run_id: str) -> None:
    task = make_task(dynamo, run_id)
    ready = move(dynamo, task, TaskState.READY)
    with pytest.raises(StaleVersionError):
        move(dynamo, task, TaskState.CANCELLED)
    with pytest.raises(IllegalTransitionError):
        move(dynamo, ready, TaskState.ACCEPTED)
    assert dynamo.tasks(run_id) == (ready,)
    assert _sort_keys(dynamo, run_id, "EVENT#") == ["EVENT#0000000000", "EVENT#0000000001"]


def test_a_move_of_a_missing_record_is_an_error(dynamo: DynamoRecords, run_id: str) -> None:
    task = make_task(dynamo, run_id).model_copy(update={"task_id": "documentation"})
    with pytest.raises(StoreError, match="has no record"):
        move(dynamo, task, TaskState.READY)


def test_eight_threads_submitting_one_key_make_one_run(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    index, manifest = _inputs(bundle)
    results = _race(8, lambda _: dynamo.submit(index, manifest, "key-1", OWNER, T0))
    assert all(not isinstance(result, Exception) for result in results), results
    assert len({result.run.run_id for result in results}) == 1
    assert [result.created for result in results].count(True) == 1
    assert len(dynamo.events(results[0].run.run_id)) == 1


def test_threads_submitting_one_key_with_different_content_have_one_winner(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    first, manifest = _inputs(bundle)
    bundle.files["brief.md"] += b"\nOne more requirement.\n"
    second = bundle.index()
    results = _race(
        8, lambda i: dynamo.submit(first if i % 2 else second, manifest, "key-1", OWNER, T0)
    )
    won = [result for result in results if not isinstance(result, Exception)]
    lost = [result for result in results if isinstance(result, Exception)]
    assert len({result.run.input_revision for result in won}) == 1
    assert [result.created for result in won].count(True) == 1
    assert len(won) + len(lost) == 8
    assert lost
    assert all(isinstance(error, IdempotencyConflictError) for error in lost)


def test_two_threads_moving_one_record_from_one_version_have_one_winner(
    dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    results = _race(2, lambda _: move(dynamo, task, TaskState.READY))
    errors = [result for result in results if isinstance(result, Exception)]
    moved = [result for result in results if isinstance(result, TaskRecord)]
    assert len(moved) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], StaleVersionError)
    assert dynamo.tasks(run_id) == (moved[0],)
    assert len(dynamo.events(run_id)) == 2


def test_two_threads_moving_the_run_from_one_version_have_one_winner(
    dynamo: DynamoRecords, run_id: str
) -> None:
    run = dynamo.run(run_id)

    def go(_: int) -> RunRecord:
        return dynamo.advance(
            run, RunState.RUNNING, actor=CONTROLLER, at=T0, rationale="capacity is free"
        )

    results = _race(2, go)
    assert sum(isinstance(result, RunRecord) for result in results) == 1
    assert sum(isinstance(result, StaleVersionError) for result in results) == 1
    assert dynamo.run(run_id).version == 2
    assert len(dynamo.events(run_id)) == 2


def test_thirty_two_moves_of_different_tasks_leave_no_gaps_in_the_events(
    dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    dynamo = DynamoRecords(table, dynamodb, deadline_seconds=60)
    tasks = [make_task(dynamo, run_id, f"task-{number}") for number in range(32)]
    results = _race(32, lambda index: move(dynamo, tasks[index], TaskState.READY))
    assert all(isinstance(result, TaskRecord) for result in results), results
    assert {task.state for task in dynamo.tasks(run_id)} == {TaskState.READY}
    assert _sort_keys(dynamo, run_id, "EVENT#") == [f"EVENT#{n:010d}" for n in range(33)]
    events = dynamo.events(run_id)
    assert len({event.event_id for event in events}) == 33
    assert sorted(event.task_id or "" for event in events[1:]) == sorted(t.task_id for t in tasks)


def test_lists_and_events_are_read_across_pages(
    dynamodb: "DynamoDBClient", table: str, run_id: str, dynamo: DynamoRecords
) -> None:
    first = make_task(dynamo, run_id, "task-1")
    make_task(dynamo, run_id, "task-2")
    make_task(dynamo, run_id, "task-3")
    for number in (1, 2, 3, 4, 5):
        make_attempt(dynamo, first, number)
    record: Any = first
    for target in (TaskState.READY, TaskState.RUNNING, TaskState.READY, TaskState.RUNNING):
        record = move(dynamo, record, target)

    small = DynamoRecords(table, dynamodb, page_size=2)
    calls = _count_queries(dynamodb)
    assert small.events(run_id) == dynamo.events(run_id)
    assert len(calls) >= 3
    calls.clear()
    assert small.tasks(run_id) == dynamo.tasks(run_id)
    assert len(small.tasks(run_id)) == 3
    assert len(calls) >= 4
    calls.clear()
    found = small.attempts(run_id, "task-1")
    assert [attempt.number for attempt in found] == [1, 2, 3, 4, 5]
    assert len(calls) >= 3


def test_every_attribute_name_in_an_expression_is_aliased(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    seen: list[dict[str, Any]] = []

    def capture(params: dict[str, Any], **_: Any) -> None:
        seen.append(params)

    for call in ("TransactWriteItems", "Query"):
        dynamodb.meta.events.register(f"provide-client-params.dynamodb.{call}", capture)
    task = make_task(dynamo, run_id)
    move(dynamo, task, TaskState.READY)
    dynamo.tasks(run_id)
    dynamo.submit(*_inputs(Bundle()), "key-2", OWNER, T0)
    flat = [
        *(next(iter(item.values())) for params in seen for item in params.get("TransactItems", [])),
        *(params for params in seen if "KeyConditionExpression" in params),
    ]
    assert len(flat) >= 8
    assert [_no_bare_names(params) for params in flat] == [[] for _ in flat]


def test_a_throttled_transaction_is_retried(dynamo: DynamoRecords, run_id: str) -> None:
    throttled = {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}
    cancelled = {
        "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
        "CancellationReasons": [{"Code": "ThrottlingError"}, {"Code": "None"}],
    }
    calls = _answer_transactions(dynamo.client, [throttled, cancelled, throttled])
    task = make_task(dynamo, run_id)
    assert len(calls) == 4
    assert dynamo.tasks(run_id) == (task,)


def test_a_refusal_that_is_not_a_condition_becomes_a_store_error(
    dynamo: DynamoRecords, run_id: str
) -> None:
    cancelled = {
        "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
        "CancellationReasons": [{"Code": "ValidationError"}, {"Code": "None"}],
    }
    invalid = {"Error": {"Code": "ValidationException", "Message": "bad item"}}
    _answer_transactions(dynamo.client, [cancelled, invalid])
    task = TaskRecord(
        schema_version="1.0",
        run_id=run_id,
        task_id="documentation",
        input_revision=dynamo.run(run_id).input_revision,
        state=TaskState.PENDING,
        version=0,
        updated_at=T0,
    )
    with pytest.raises(StoreError, match="ValidationError"):
        dynamo.create(task)
    with pytest.raises(StoreError, match="ValidationException bad item"):
        dynamo.create(task)
    assert dynamo.tasks(run_id) == ()


def test_a_record_too_big_for_an_item_is_refused_with_its_size(
    dynamo: DynamoRecords, run_id: str
) -> None:
    check = CheckRecord(
        check_id="unit-tests",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.PASSED,
        commit=COMMIT,
        detail="x" * 420_000,
    )
    big = CandidateRecord(
        schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT, checks=(check,)
    )
    with pytest.raises(StoreError, match=rf"RUN#{run_id} CANDIDATE is 42\d{{4}} bytes"):
        dynamo.save_candidate(big)
    assert dynamo.candidate(run_id) is None


def test_an_attempt_number_past_the_key_width_is_refused(
    dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    with pytest.raises(StoreError, match="past 999999"):
        make_attempt(dynamo, task, 1_000_000)
    make_attempt(dynamo, task, 999_999)
    assert [a.number for a in dynamo.attempts(run_id, task.task_id)] == [999_999]


def test_a_move_that_committed_before_the_client_saw_it_returns_the_moved_record(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    _lose_the_reply(dynamodb)
    moved = move(dynamo, task, TaskState.READY)
    assert dynamo.tasks(run_id) == (moved,)
    assert len(dynamo.events(run_id)) == 2
    with pytest.raises(StaleVersionError):
        move(dynamo, task, TaskState.CANCELLED, 5)


def test_a_run_move_that_committed_before_the_client_saw_it_returns_the_moved_run(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    _lose_the_reply(dynamodb)
    run = dynamo.advance(
        dynamo.run(run_id), RunState.RUNNING, actor=CONTROLLER, at=T0, rationale="capacity is free"
    )
    assert dynamo.run(run_id) == run
    assert len(dynamo.events(run_id)) == 2


def test_a_create_that_committed_before_the_client_saw_it_returns_the_record(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    _lose_the_reply(dynamodb)
    task = make_task(dynamo, run_id)
    assert dynamo.tasks(run_id) == (task,)
    with pytest.raises(StoreError, match="already has a record"):
        dynamo.create(task)


def test_a_submission_that_committed_before_the_client_saw_it_is_created(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, bundle: Bundle
) -> None:
    _lose_the_reply(dynamodb)
    index, manifest = _inputs(bundle)
    submission = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    assert submission.created
    assert len(dynamo.events(submission.run.run_id)) == 1
    assert not dynamo.submit(index, manifest, "key-1", OWNER, T0).created


def test_a_second_caller_with_identical_arguments_is_refused(
    dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    with pytest.raises(StoreError, match="already has a record"):
        dynamo.create(task)
    ready = move(dynamo, task, TaskState.READY)
    with pytest.raises(StaleVersionError):
        move(dynamo, task, TaskState.READY)
    assert dynamo.tasks(run_id) == (ready,)
    assert len(dynamo.events(run_id)) == 2


def test_the_token_that_marks_a_write_is_not_part_of_what_reads_return(
    dynamo: DynamoRecords, run_id: str
) -> None:
    task = move(dynamo, make_task(dynamo, run_id), TaskState.READY)
    item = _item(dynamo, f"RUN#{run_id}", f"TASK#{task.task_id}")
    assert item is not None
    assert "token" not in task.model_dump()
    assert "token" not in item["record"]["S"]
    assert dynamo.tasks(run_id) == (task,)


def test_a_second_writer_between_a_lost_move_and_the_read_back_makes_it_stale(
    dynamodb: "DynamoDBClient", rival_dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    dynamo = DynamoRecords(table, dynamodb)
    rival = DynamoRecords(table, rival_dynamodb)
    task = make_task(dynamo, run_id)

    def rival_moves() -> None:
        (stored,) = rival.tasks(run_id)
        move(rival, stored, TaskState.RUNNING, 5)

    _lose_the_reply(dynamodb)
    _write_between(dynamodb, rival_moves)
    with pytest.raises(StaleVersionError):
        move(dynamo, task, TaskState.READY)
    (stored,) = dynamo.tasks(run_id)
    assert (stored.state, stored.version) == (TaskState.RUNNING, 2)
    assert [(e.new_state, e.new_version) for e in dynamo.events(run_id)[1:]] == [
        ("ready", 1),
        ("running", 2),
    ]


def test_a_second_writer_between_a_lost_create_and_the_read_back_is_a_conflict(
    dynamodb: "DynamoDBClient", rival_dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    dynamo = DynamoRecords(table, dynamodb)
    rival = DynamoRecords(table, rival_dynamodb)

    def rival_moves() -> None:
        (stored,) = rival.tasks(run_id)
        move(rival, stored, TaskState.READY, 5)

    _lose_the_reply(dynamodb)
    _write_between(dynamodb, rival_moves)
    with pytest.raises(StoreError, match="already has a record"):
        make_task(dynamo, run_id)
    (stored,) = dynamo.tasks(run_id)
    assert (stored.state, stored.version) == (TaskState.READY, 1)
    assert len(dynamo.events(run_id)) == 2


def test_a_read_timeout_on_a_committed_create_returns_the_record(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    _time_out_after_commit(dynamodb)
    task = make_task(dynamo, run_id)
    assert dynamo.tasks(run_id) == (task,)


def test_a_read_timeout_on_a_committed_move_returns_the_moved_record(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    _time_out_after_commit(dynamodb)
    moved = move(dynamo, task, TaskState.READY)
    assert dynamo.tasks(run_id) == (moved,)
    assert len(dynamo.events(run_id)) == 2


def test_a_read_timeout_on_a_committed_submission_is_created(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, bundle: Bundle
) -> None:
    _time_out_after_commit(dynamodb)
    index, manifest = _inputs(bundle)
    submission = dynamo.submit(index, manifest, "key-1", OWNER, T0)
    assert submission.created
    assert len(dynamo.events(submission.run.run_id)) == 1


def test_a_write_that_ran_out_of_time_says_it_may_have_been_written(
    dynamodb: "DynamoDBClient", table: str, dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    hasty = DynamoRecords(table, dynamodb, deadline_seconds=0)
    throttled = {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}
    _answer_transactions(dynamodb, [throttled] * 50)
    with pytest.raises(StoreError, match="may have been written"):
        hasty.create(task.model_copy(update={"task_id": "documentation"}))
    with pytest.raises(StoreError, match="may have been written"):
        move(hasty, task, TaskState.READY)
    candidate = CandidateRecord(
        schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT
    )
    with pytest.raises(StoreError, match="may have been written"):
        hasty.save_candidate(candidate)
    assert dynamo.tasks(run_id) == (task,)


def test_a_write_to_a_table_that_never_answers_is_a_store_error(
    silent_client: "DynamoDBClient", table: str, dynamo: DynamoRecords, run_id: str
) -> None:
    task = make_task(dynamo, run_id)
    deaf = DynamoRecords(table, silent_client, deadline_seconds=3)
    with pytest.raises(StoreError, match="could not be read"):
        deaf.create(task.model_copy(update={"task_id": "documentation"}))
    with pytest.raises(StoreError, match="could not be read"):
        move(deaf, task, TaskState.READY)
    assert dynamo.tasks(run_id) == (task,)


def test_a_read_from_a_table_that_never_answers_is_a_store_error(
    silent_client: "DynamoDBClient", table: str, run_id: str
) -> None:
    deaf = DynamoRecords(table, silent_client, deadline_seconds=3)
    for read in (deaf.run, deaf.events, deaf.tasks, deaf.candidate):
        with pytest.raises(StoreError, match="could not be read") as raised:
            read(run_id)
        assert not isinstance(raised.value, UnknownRunError)


def _throttle_reads(client: "DynamoDBClient", count: int) -> list[int]:
    calls: list[int] = []
    throttled = {
        "ResponseMetadata": {},
        "Error": {"Code": "ThrottlingException", "Message": "slow down"},
    }

    def answer(**_: Any) -> Any:
        calls.append(1)
        if len(calls) <= count:
            return SimpleNamespace(status_code=400, headers={}, content=b""), throttled
        return None

    client.meta.events.register_first("before-call.dynamodb.GetItem", answer)
    return calls


def test_a_throttled_read_is_retried(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    calls = _throttle_reads(dynamodb, 2)
    assert dynamo.run(run_id).run_id == run_id
    assert len(calls) == 3


def test_a_read_that_stays_throttled_gives_up_at_the_deadline(
    dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    _throttle_reads(dynamodb, 1000)
    with pytest.raises(StoreError, match="kept throttling"):
        DynamoRecords(table, dynamodb, deadline_seconds=0).run(run_id)


def _summary(run_id: str) -> RunSummary:
    return RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks=dict.fromkeys(TaskState, 0),
        attempts=1,
        settled_usd="0.01",
        updated_at=T0,
    )


def _ration(dynamodb: "DynamoDBClient", table: str, per_call: int) -> list[int]:
    """Make the table answer at most `per_call` keys of a batch read and leave the rest unprocessed."""
    sizes: list[int] = []
    real: Any = dynamodb.batch_get_item

    def rationed(**request: Any) -> Any:
        keys = request["RequestItems"][table]["Keys"]
        sizes.append(len(keys))
        taken = {table: {"Keys": keys[:per_call]}}
        response = real(RequestItems=taken) if per_call else {"Responses": {}}
        rest = keys[per_call:]
        response["UnprocessedKeys"] = {table: {"Keys": rest}} if rest else {}
        return response

    dynamodb.batch_get_item = rationed  # type: ignore[method-assign]
    return sizes


def test_a_batch_read_never_asks_for_more_than_a_hundred_keys(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    sizes: list[int] = []
    real = dynamodb.batch_get_item

    def counted(**request: Any) -> Any:
        sizes.append(len(next(iter(request["RequestItems"].values()))["Keys"]))
        return real(**request)

    dynamodb.batch_get_item = counted  # type: ignore[method-assign]
    dynamo.save_summary(_summary(run_id))
    found = dynamo.summaries([run_id, *(f"run-{n:04d}" for n in range(250))])
    assert list(found) == [run_id]
    assert sizes == [100, 100, 51]


def test_keys_the_table_leaves_unprocessed_are_read_again(
    dynamodb: "DynamoDBClient", dynamo: DynamoRecords, run_id: str
) -> None:
    dynamo.save_summary(_summary(run_id))
    sizes = _ration(dynamodb, dynamo.table_name, 1)
    ids = [f"run-{n:04d}" for n in range(3)]
    assert dynamo.summaries([*ids, run_id]) == {run_id: _summary(run_id)}
    assert sizes == [4, 3, 2, 1]


def test_keys_that_stay_unprocessed_end_at_the_deadline(
    dynamodb: "DynamoDBClient", table: str, run_id: str
) -> None:
    _ration(dynamodb, table, 0)
    with pytest.raises(StoreError, match="unread"):
        DynamoRecords(table, dynamodb, deadline_seconds=0.2).summaries([run_id])


def test_a_batch_read_is_consistent_like_every_other_base_table_read(
    dynamodb: "DynamoDBClient", table: str, dynamo: DynamoRecords, run_id: str
) -> None:
    seen: list[Any] = []
    real: Any = dynamodb.batch_get_item

    def watching(**request: Any) -> Any:
        seen.append(request["RequestItems"][table]["ConsistentRead"])
        return real(**request)

    dynamodb.batch_get_item = watching  # type: ignore[method-assign]
    dynamo.save_summary(_summary(run_id))
    assert dynamo.summaries([run_id]) == {run_id: _summary(run_id)}
    assert seen == [True]


def test_a_summary_item_that_is_not_the_runs_own_counts_as_missing(
    dynamodb: "DynamoDBClient", table: str, dynamo: DynamoRecords, run_id: str, bundle: Bundle
) -> None:
    other = dynamo.submit(*_inputs(bundle), "second", OWNER, T0).run.run_id
    key = {"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "SUMMARY"}}
    dynamodb.put_item(TableName=table, Item={**key, "version": {"N": "1"}})
    assert dynamo.summaries([run_id]) == {}
    stranger = _summary(other).model_dump_json()
    dynamodb.put_item(TableName=table, Item={**key, "record": {"S": stranger}})
    assert dynamo.summaries([run_id]) == {}
    dynamodb.put_item(TableName=table, Item={**key, "record": {"S": "{not json"}})
    assert dynamo.summaries([run_id]) == {}
    dynamo.save_summary(_summary(run_id))
    assert dynamo.summaries([run_id, other]) == {run_id: _summary(run_id)}

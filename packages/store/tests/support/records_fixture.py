from datetime import UTC, datetime, timedelta

from bundle_fixture import COMMIT, Bundle
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.dynamo import DynamoRecords
from relay_store.local import LocalStore
from relay_store.records import Records

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="local")


def submit_run(records: Records, bundle: Bundle, key: str = "key-1", at: datetime = T0) -> str:
    """Queue the bundle's run on either store and return its id."""
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    return records.submit(bundle.index(), manifest, key, OWNER, at).run.run_id


def make_task(records: Records, run_id: str, task_id: str = "rust-implementation") -> TaskRecord:
    record = TaskRecord(
        schema_version="1.0",
        run_id=run_id,
        task_id=task_id,
        input_revision=records.run(run_id).input_revision,
        state=TaskState.PENDING,
        version=0,
        updated_at=T0,
    )
    records.create(record)
    return record


def make_attempt(
    records: Records,
    task: TaskRecord,
    number: int,
    route_policy: str | None = None,
    rung: int = 0,
) -> AttemptRecord:
    record = AttemptRecord(
        schema_version="1.0",
        run_id=task.run_id,
        task_id=task.task_id,
        attempt_id=f"{task.task_id}-{number}",
        number=number,
        input_revision=task.input_revision,
        state=AttemptState.CLAIMED,
        version=0,
        holder="local-worker",
        fencing_token=number,
        base_commit=COMMIT,
        route_policy=route_policy,
        rung=rung,
        updated_at=T0,
    )
    records.create(record)
    return record


def move[R: (RunRecord, TaskRecord, AttemptRecord)](
    records: Records, record: R, target: TaskState | AttemptState | RunState, minutes: int = 1
) -> R:
    return records.advance(
        record, target, actor=CONTROLLER, at=T0 + timedelta(minutes=minutes), rationale="because"
    )


def damage_run(records: Records, run_id: str, text: str = "{not json") -> None:
    """Overwrite the stored run record with `text`, which by default does not load."""
    if isinstance(records, LocalStore):
        (records._run_directory(run_id) / "run.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"RUN#{run_id}", "RUN", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_task(records: Records, task: TaskRecord, text: str = "{not json") -> None:
    """Overwrite the stored task record with `text`, which by default does not load."""
    if isinstance(records, LocalStore):
        path = records._run_directory(task.run_id) / "tasks" / task.task_id / "task.json"
        path.write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"RUN#{task.run_id}", f"TASK#{task.task_id}", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_attempt(records: Records, attempt: AttemptRecord, text: str = "{not json") -> None:
    """Overwrite the stored attempt record with `text`, which by default does not load."""
    if isinstance(records, LocalStore):
        directory = records._run_directory(attempt.run_id) / "tasks" / attempt.task_id
        (directory / "attempts" / str(attempt.number) / "attempt.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    sort = f"ATTEMPT#{attempt.task_id}#{attempt.number:06d}"
    item = records._get(f"RUN#{attempt.run_id}", sort, 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage(records: Records, question: Question, text: str = "{not json") -> None:
    """Overwrite the stored question with `text`, which by default does not load."""
    if isinstance(records, LocalStore):
        run = records._run_directory(question.run_id)
        (run / "questions" / f"{question.question_id}.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"RUN#{question.run_id}", f"QUESTION#{question.question_id}", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)

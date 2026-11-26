from datetime import UTC, datetime, timedelta

from bundle_fixture import COMMIT, Bundle
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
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
    if isinstance(records, LocalStore):
        return records.submit(bundle.store_in(records), key, OWNER, at).run.run_id
    assert isinstance(records, DynamoRecords)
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


def make_attempt(records: Records, task: TaskRecord, number: int) -> AttemptRecord:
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

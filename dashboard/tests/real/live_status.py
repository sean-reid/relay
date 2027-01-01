"""The live scenario: a running run with three tasks, each attempt saying something different."""

from datetime import UTC, datetime, timedelta
from typing import Any

from seed import Seeder
from spend_fixture import evidence, keep

from records_fixture import CONTROLLER
from relay_domain.progress import STALE_AFTER, LiveStatus, LiveStep
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.evidence import PROVISIONAL_DETAIL
from relay_store.summary import refresh

MINUTE = timedelta(minutes=1)


def _moved(now: datetime) -> dict[str, Any]:
    return {"actor": CONTROLLER, "at": now - 6 * MINUTE, "rationale": "it started"}


def seed(seeder: Seeder, name: str) -> dict[str, Any]:
    """`api` heard from the model a moment ago, `cli` has been silent for four minutes, and the
    worker has stopped writing about `guide`."""
    if name != "live":
        return {}
    now = datetime.now(UTC)
    records = seeder.backend.records
    run = seeder.submit("store-seam", now - 8 * MINUTE)
    run = seeder.move(run, RunState.RUNNING, at=now - 7 * MINUTE)
    said = {
        "api": (timedelta(seconds=5), timedelta(seconds=20)),
        "cli": (timedelta(seconds=5), 4 * MINUTE),
        "guide": (STALE_AFTER + MINUTE, STALE_AFTER + MINUTE),
    }
    for task_id, (written, called) in said.items():
        task = TaskRecord(
            schema_version="1.0",
            run_id=run.run_id,
            task_id=task_id,
            input_revision=run.input_revision,
            state=TaskState.PENDING,
            version=0,
            updated_at=now - 7 * MINUTE,
        )
        attempt = AttemptRecord(
            schema_version="1.0",
            run_id=run.run_id,
            task_id=task_id,
            attempt_id=f"{task_id}-1",
            number=1,
            input_revision=run.input_revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder="local-worker",
            fencing_token=1,
            base_commit=run.source_commit,
            updated_at=now - 6 * MINUTE,
        )
        records.create(task)
        records.create(attempt)
        task = records.advance(task, TaskState.READY, **_moved(now))
        records.advance(task, TaskState.RUNNING, **_moved(now))
        records.advance(attempt, AttemptState.RUNNING, **_moved(now))
        keep(seeder.backend, evidence(run.run_id, task_id, 1, detail=PROVISIONAL_DETAIL))
        records.save_live(
            LiveStatus(
                schema_version="1.0",
                run_id=run.run_id,
                task_id=task_id,
                attempt=1,
                step=LiveStep.WORKING,
                started_at=now - 6 * MINUTE,
                at=now - written,
                last_request_at=now - called,
                requests=3,
                spent_nanos=420_000_000,
            )
        )
    assert refresh(records, seeder.backend.evidence, run.run_id) is None
    return {"live": run.run_id}

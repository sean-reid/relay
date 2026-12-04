from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_domain.events import Actor, ActorKind, EntityKind
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord, queue
from relay_domain.states import RunState

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
EVENT_ID = UUID("00000000-0000-4000-8000-000000000001")


def _index(manifest: RunManifest) -> BundleIndex:
    files = (BundleFile(path="run.yaml", sha256="a" * 64, size=10),)
    return BundleIndex(
        schema_version="1.0",
        manifest_sha256=manifest_hash(manifest),
        content_sha256=content_hash(files),
        files=files,
    )


def test_queueing_binds_the_run_to_its_inputs(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    index = _index(manifest)
    record, event = queue(
        manifest,
        index,
        run_id="run-0001",
        idempotency_key="key-1",
        actor=OWNER,
        at=T0,
        event_id=EVENT_ID,
    )
    assert (record.state, record.version) == (RunState.QUEUED, 1)
    assert record.input_revision == index.content_sha256
    assert record.manifest_sha256 == index.manifest_sha256
    assert record.source_commit == manifest.source.commit
    assert record.deadline_at == T0 + timedelta(hours=72)
    assert record.model_dump(mode="json")["budget_total_usd"] == "20.00"

    assert (event.entity, event.run_id) == (EntityKind.RUN, "run-0001")
    assert (event.prior_state, event.new_state) == ("ready", "queued")
    assert (event.prior_version, event.new_version) == (0, 1)
    assert event.input_revision == index.content_sha256
    assert event.evidence == (f"inputs/{index.content_sha256}",)


def test_a_run_with_an_escalation_pool_records_the_gross_ceiling(run_data: dict[str, Any]) -> None:
    run_data["execution"]["escalation"] = {"to": "top-code@1"}
    run_data["budget"]["escalation_model_usd"] = "12.00"
    manifest = RunManifest.model_validate(run_data)
    record, _ = queue(
        manifest,
        _index(manifest),
        run_id="run-0001",
        idempotency_key="key-1",
        actor=OWNER,
        at=T0,
        event_id=EVENT_ID,
    )
    assert record.model_dump(mode="json")["budget_total_usd"] == "32.00"


@pytest.mark.parametrize("key", ["", "two words", "x" * 256, "café"])
def test_an_idempotency_key_is_short_printable_ascii(run_data: dict[str, Any], key: str) -> None:
    manifest = RunManifest.model_validate(run_data)
    with pytest.raises(ValidationError):
        queue(
            manifest,
            _index(manifest),
            run_id="run-0001",
            idempotency_key=key,
            actor=OWNER,
            at=T0,
            event_id=EVENT_ID,
        )


def test_a_record_round_trips_through_json(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    record, _ = queue(
        manifest,
        _index(manifest),
        run_id="run-0001",
        idempotency_key="key-1",
        actor=OWNER,
        at=T0,
        event_id=EVENT_ID,
    )
    assert RunRecord.model_validate_json(record.model_dump_json()) == record

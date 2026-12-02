"""The Lambda entry point, from the environment and an event to a started machine."""

from datetime import timedelta

import pytest

import relay_lifecycle.handler as handler
from relay_domain.lifecycle import HostUpdate, Sleep
from relay_lifecycle.aws import Aws
from relay_lifecycle.connection import ManifestInputs, open_store, store_clients
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError
from rig_fixture import Rig


def test_the_schedule_event_starts_a_stopped_machine_that_has_work(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.submit()
    for name, value in rig.environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(handler, "clients", lambda: Aws(rig.ec2, rig.ssm, rig.sns))
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    found = handler.handle({"source": "schedule"}, None)
    assert (found["source"], found["start"], found["started"]) == ("schedule", True, True)
    for stub in rig.stubs:
        stub.assert_no_pending_responses()


def test_an_event_that_names_another_source_is_logged_as_unknown(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in rig.environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(handler, "clients", lambda: Aws(rig.ec2, rig.ssm, rig.sns))
    rig.parameters()
    rig.instance("stopping", rig.now)
    assert handler.handle({"source": "a run's free text"}, None)["source"] == "unknown"


def test_a_missing_variable_is_named(rig: Rig) -> None:
    environ = {name: value for name, value in rig.environ.items() if name != "RELAY_TOPIC_ARN"}
    with pytest.raises(StoreError, match="RELAY_TOPIC_ARN"):
        handler.tick(environ, Aws(rig.ec2, rig.ssm, rig.sns), rig.store, rig.now, "schedule")


def test_the_manifest_is_read_alone_and_a_damaged_one_is_refused(rig: Rig) -> None:
    run_id = rig.submit()
    revision = rig.store.records.run(run_id).input_revision
    inputs: ManifestInputs = rig.store.inputs
    assert inputs.manifest(revision).execution.deadline_hours > 0
    key = f"inputs/{revision}/manifest.json"
    inputs.client.put_object(Bucket=inputs.bucket, Key=key, Body=b"{not json")
    with pytest.raises(StoreError, match="damaged"):
        inputs.manifest(revision)
    with pytest.raises(StoreError):
        inputs.manifest("not-a-hash")


def test_a_tick_that_changes_nothing_writes_nothing(rig: Rig) -> None:
    at = rig.now
    rig.store.lifecycle.sleep(
        Sleep(
            slept_at=at,
            wake_at=None,
            cutover_at=at,
            parked=(),
            release="v1.0.0",
            limit_usd="1.00",
            status=0,
            host_update=HostUpdate.OK,
        ),
        at,
    )
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.tick()
    record = rig.store.lifecycle.read()
    assert record is not None
    assert record.version == 0


def test_a_second_invocation_keeps_the_clients_and_reads_what_was_written_since(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in rig.environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(handler, "clients", lambda: Aws(rig.ec2, rig.ssm, rig.sns))
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    assert handler.handle({"source": "schedule"}, None)["start"] is False
    _, held = handler._held[0]
    rig.submit()
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    second = handler.handle({"source": "schedule"}, None)
    assert (second["start"], second["started"], second["runs"]) == (True, True, 1)
    assert handler._held[0][1] is held
    assert len(handler._held) == 1
    for stub in rig.stubs:
        stub.assert_no_pending_responses()


def test_a_store_opened_over_kept_clients_reads_through_them(rig: Rig) -> None:
    held = store_clients(rig.environ)
    store = open_store(rig.environ, held)
    assert isinstance(store.records, DynamoRecords)
    assert store.records.client is held.dynamodb
    assert store.inputs.client is held.s3
    assert store.lifecycle.read() is None

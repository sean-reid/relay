"""The Lambda entry point, from the environment and an event to a started machine."""

from datetime import timedelta

import pytest

import relay_lifecycle.handler as handler
from relay_domain.lifecycle import HostUpdate, Sleep
from relay_lifecycle.aws import Aws
from relay_lifecycle.connection import ManifestInputs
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

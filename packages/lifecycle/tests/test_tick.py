"""A whole tick: a real store on DynamoDB Local and S3, EC2, SSM and SNS stubbed to the models."""

import json
import logging
from datetime import timedelta

import pytest

from records_fixture import OWNER, T0
from relay_domain.control import Wanted
from relay_domain.lifecycle import AlertKind, Beat, HostUpdate, Parked, Sleep, Why
from relay_domain.work import MONTH_ACTOR
from relay_lifecycle.connection import open_store
from relay_store.errors import DamagedLifecycleError, StoreError
from rig_fixture import Rig
from s3_server import closed_endpoint

LAUNCHED = T0 + timedelta(days=1) - timedelta(hours=2)


def slept(rig: Rig, parked: tuple[Parked, ...] = (), limit: str = "40.00") -> Sleep:
    at = rig.now - timedelta(minutes=30)
    found = Sleep(
        slept_at=at,
        wake_at=rig.now + timedelta(hours=1),
        cutover_at=T0 - timedelta(days=1),
        parked=parked,
        release="v1.0.0",
        limit_usd=limit,
        status=0,
        host_update=HostUpdate.OK,
    )
    rig.store.lifecycle.sleep(found, at)
    return found


def test_a_stopped_machine_with_work_is_started(rig: Rig) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    found = rig.tick()
    assert found["start"] is True
    assert found["started"] is True
    assert found["reason"] == "work"
    assert found["runs"] == 1
    assert rig.messages() == []
    assert "StartInstances" in rig.operations


def test_a_stopped_machine_with_nothing_to_do_is_left_alone(rig: Rig) -> None:
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    found = rig.tick()
    assert (found["start"], found["started"], found["reason"]) == (False, False, "no_work")
    assert "StartInstances" not in rig.operations


@pytest.mark.parametrize("state", ["pending", "running"])
def test_a_machine_that_is_up_is_never_started(rig: Rig, state: str) -> None:
    rig.submit()
    rig.store.lifecycle.beat(
        Beat(at=rig.now, host="relay", started_at=rig.now, cycle=1, boot=None, step=None)
    )
    rig.parameters()
    rig.instance(state, rig.now - timedelta(minutes=5))
    found = rig.tick()
    assert (found["start"], found["reason"]) == (False, "up")
    assert "StartInstances" not in rig.operations


def test_a_stopping_machine_waits_for_the_next_tick(rig: Rig) -> None:
    rig.submit()
    rig.parameters()
    rig.instance("stopping", LAUNCHED)
    found = rig.tick()
    assert (found["start"], found["reason"]) == (False, "stopping")
    assert not any(name in rig.operations for name in ("StartInstances", "Query"))


def test_a_run_the_loop_parked_waits_until_the_owner_acts_on_it(rig: Rig) -> None:
    run_id = rig.submit()
    version = rig.store.records.run(run_id).version
    slept(rig, (Parked(run_id=run_id, version=version, why=Why.BACKOFF),))
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    found = rig.tick()
    assert (found["start"], found["parked"]) == (False, 1)
    rig.store.control.request(run_id, Wanted.PAUSED, OWNER, rig.now - timedelta(minutes=1))
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    found = rig.tick()
    assert (found["start"], found["parked"]) == (True, 0)


def test_a_raised_limit_starts_a_machine_the_month_held(rig: Rig) -> None:
    rig.submit()
    slept(rig, limit="40.00")
    rig.store.control.set_store(True, MONTH_ACTOR, rig.now - timedelta(hours=1))
    rig.parameters(limit="40.00")
    rig.instance("stopped", LAUNCHED)
    found = rig.tick()
    assert (found["start"], found["month_held"]) == (False, True)
    rig.parameters(limit="60.00")
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    found = rig.tick()
    assert (found["start"], found["reason"], found["limit"]) == (True, "month_limit", "60.00")


@pytest.mark.parametrize(
    ("state", "key"),
    [("terminated", "start_failed:terminated"), ("shutting-down", "start_failed:shutting-down")],
)
def test_a_machine_that_cannot_start_alerts_once(rig: Rig, state: str, key: str) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance(state, LAUNCHED)
    rig.message()
    first = rig.tick()
    assert first["notice"] == "raise start_failed"
    assert len(rig.messages()) == 1
    alert = rig.alert()
    assert alert is not None
    assert (alert.kind, alert.key) == (AlertKind.START_FAILED, key)
    rig.parameters()
    rig.instance(state, LAUNCHED)
    second = rig.tick(rig.now + timedelta(minutes=5))
    assert second["notice"] is None
    assert rig.messages() == []


def test_a_parameter_that_names_no_instance_alerts_and_never_starts(rig: Rig) -> None:
    rig.submit()
    rig.parameters(instance=None)
    rig.message()
    found = rig.tick()
    assert (found["state"], found["start"], found["instance"]) == ("none", False, None)
    assert "DescribeInstances" not in rig.operations
    assert "StartInstances" not in rig.operations
    assert "no instance" in rig.messages()[0]


def test_a_refused_start_alerts_once_and_a_wrong_state_does_not(rig: Rig) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_refused("IncorrectInstanceState")
    found = rig.tick()
    assert (found["started"], found["start_error"], found["notice"]) == (
        False,
        "IncorrectInstanceState",
        None,
    )
    assert rig.messages() == []
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_refused("UnauthorizedOperation")
    rig.message()
    assert rig.tick()["notice"] == "raise start_failed"
    assert len(rig.messages()) == 1
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_refused("UnauthorizedOperation")
    assert rig.tick(rig.now + timedelta(minutes=5))["notice"] is None
    assert rig.messages() == []


def test_a_start_that_works_clears_the_alert_of_the_one_that_did_not(rig: Rig) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_refused("UnauthorizedOperation")
    rig.message()
    rig.tick()
    assert rig.alert() is not None
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    assert rig.tick(rig.now + timedelta(minutes=5))["notice"] == "clear"
    assert rig.alert() is None
    assert rig.messages() == []


def test_a_silent_machine_with_work_alerts_once_and_a_beat_clears_it(rig: Rig) -> None:
    rig.submit()
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    rig.message()
    first = rig.tick()
    assert first["notice"] == "raise no_heartbeat"
    assert "not beating" in rig.messages()[0]
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    assert rig.tick(rig.now + timedelta(minutes=1))["notice"] is None
    assert rig.messages() == []
    later = rig.now + timedelta(minutes=2)
    rig.store.lifecycle.beat(
        Beat(at=later, host="relay", started_at=later, cycle=2, boot=None, step=None)
    )
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    assert rig.tick(later)["notice"] == "clear"
    assert rig.alert() is None
    assert "Query" not in rig.operations


def test_a_machine_that_is_idle_with_no_beat_does_not_alarm(rig: Rig) -> None:
    rig.parameters()
    rig.instance("running", rig.now - timedelta(hours=1))
    found = rig.tick()
    assert (found["notice"], found["work_now"]) == (None, False)


def test_an_unreachable_store_starts_a_stopped_machine(rig: Rig) -> None:
    dead = open_store({**rig.environ, "RELAY_AWS_ENDPOINT_DYNAMODB": closed_endpoint()})
    rig.store = dead
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    with pytest.raises(StoreError):
        rig.tick()
    assert "StartInstances" in rig.operations


def test_the_log_line_holds_ids_states_and_counts(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    with caplog.at_level(logging.INFO, logger="relay_lifecycle"):
        found = rig.tick(source="api")
    lines = [r.getMessage() for r in caplog.records if r.name == "relay_lifecycle"]
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert logged == found
    assert logged["source"] == "api"
    assert logged["instance"] == "i-0123456789abcdef0"
    assert logged["limit"] == "40.00"
    assert {"state", "reason", "runs", "damaged", "parked", "work_now"} <= set(logged)


def test_a_damaged_lifecycle_record_still_starts_the_machine_then_fails_loudly(rig: Rig) -> None:
    rig.submit()
    rig.store.records.client.put_item(  # type: ignore[attr-defined]
        TableName=rig.store.records.table_name,  # type: ignore[attr-defined]
        Item={
            "pk": {"S": "LIFECYCLE"},
            "sk": {"S": "LIFECYCLE"},
            "record": {"S": "{not json"},
            "version": {"N": "0"},
            "token": {"S": "x"},
        },
    )
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()
    with pytest.raises(DamagedLifecycleError):
        rig.tick()
    assert "StartInstances" in rig.operations


def test_a_failure_that_comes_back_after_it_cleared_alerts_again(rig: Rig) -> None:
    slept(rig)
    rig.parameters()
    rig.instance("terminated", LAUNCHED)
    rig.message()
    assert rig.tick()["notice"] == "raise start_failed"
    rig.parameters()
    rig.instance("terminated", LAUNCHED)
    assert rig.tick(rig.now + timedelta(minutes=5))["notice"] is None
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    assert rig.tick(rig.now + timedelta(hours=1))["notice"] == "clear"
    assert rig.alert() is None
    assert rig.messages() == []
    rig.parameters()
    rig.instance("terminated", LAUNCHED)
    rig.message()
    assert rig.tick(rig.now + timedelta(days=7))["notice"] == "raise start_failed"
    assert len(rig.messages()) == 1

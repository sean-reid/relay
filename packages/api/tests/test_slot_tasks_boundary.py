"""Tasks of one run, written by the loop's heartbeat, are read by the API and the hung-slot check."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from idp_fixture import FakeIdp
from local_api import local_api

from api_server import call
from relay_controller.heartbeat import Beacon
from relay_controller.lifebeat import LifeBeats
from relay_domain.running_slots import RunningSlot, SlotWait
from relay_lifecycle.hung import hung_slots

RUN = "a" * 64


def test_two_tasks_of_one_run_reach_the_api_and_the_hung_slot_check(
    tmp_path: Path, idp: FakeIdp
) -> None:
    now = datetime.now(UTC)
    booted, began = now - timedelta(hours=6), now - timedelta(hours=5)
    slots = tuple(
        RunningSlot(run_id=RUN, task_id=task, step="carry", started_at=began, limit_seconds=3600.0)
        for task in ("parse", "lint")
    )
    wait = SlotWait(run_id=RUN, task_id="docs", reason="waiting for a slot", since=began)
    with local_api(tmp_path / "store", idp) as (url, backend, _):
        beats = LifeBeats(backend.lifecycle, lambda: datetime.now(UTC), print)
        Beacon(
            tmp_path,
            lambda: datetime.now(UTC),
            print,
            7,
            host="machine-1",
            started_at=booted,
            observer=beats,
            running=lambda: slots,
            waiting=lambda: (wait,),
        ).between(3, "carry")

        body = call(url, idp, "GET", "/worker").json()
        assert [(s["run_id"], s["task_id"]) for s in body["slots"]] == [
            (RUN, "parse"),
            (RUN, "lint"),
        ]
        assert [(w["run_id"], w["task_id"]) for w in body["waiting"]] == [(RUN, "docs")]
        record, listed = backend.lifecycle.read(), backend.lifecycle.slots()
        found = hung_slots(booted, record, listed, datetime.now(UTC))
        assert [slot.task_id for slot in found] == ["parse", "lint"]

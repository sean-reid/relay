from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from control_fixture import damage_store_control
from idp_fixture import FakeIdp
from lifecycle_fixture import damage as damage_lifecycle
from lifecycle_fixture import damage_slots, damage_start
from local_api import local_api, local_app, local_backend

from api_server import READ_ONLY, WRITE_ONLY, access_token, call, serve
from relay_domain.events import Actor, ActorKind
from relay_domain.held import MONTH_ACTOR
from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    Parked,
    Sleep,
    Stopped,
    Why,
)
from relay_domain.running_slots import RunningSlot, RunningSlots, SlotWait
from relay_store.backend import Backend
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import StoreUnavailableError

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
EMPTY: dict[str, Any] = dict.fromkeys(("since", "step", "wake_at", "reason", "last_seen", "alert"))
STORES = [
    "file",
    pytest.param("dynamodb", marks=pytest.mark.docker),
]


def ago(**delta: float) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def stamp(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def beat(at: datetime, **options: Any) -> Beat:
    options.setdefault("step", "carry")
    options.setdefault("started_at", ago(hours=1))
    return Beat(at=at, host="machine-1", cycle=3, boot="b-1", **options)


def sleep(slept_at: datetime, wake_at: datetime | None = None, parked: int = 0) -> Sleep:
    return Sleep(
        slept_at=slept_at,
        wake_at=wake_at,
        cutover_at=ago(days=1),
        parked=tuple(
            Parked(run_id=f"{i + 1:064d}", version=i, why=Why.HOLD) for i in range(parked)
        ),
        release="v1.4.0",
        limit_usd="40.00",
        status=0,
        host_update=HostUpdate.OK,
    )


@pytest.fixture(params=STORES)
def served(
    request: pytest.FixtureRequest, tmp_path: Path, idp: FakeIdp
) -> Iterator[tuple[str, Backend]]:
    if request.param == "file":
        with local_api(tmp_path / "store", idp) as (url, backend, _):
            yield url, backend
        return
    dynamo = DynamoRecords(request.getfixturevalue("table"), request.getfixturevalue("dynamodb"))
    backend, store = local_backend(tmp_path / "store")
    backend = replace(
        backend,
        records=dynamo,
        control=DynamoControl(dynamo),
        lifecycle=DynamoLifecycle(dynamo),
    )
    with serve(local_app(backend, store, idp)) as url:
        yield url, backend


def worker(api: str, idp: FakeIdp) -> dict[str, Any]:
    response = call(api, idp, "GET", "/worker")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_a_store_no_worker_has_touched_is_none(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, _ = served
    assert worker(api, idp) == {"state": "none", **EMPTY}


def test_a_fresh_beat_in_a_step_is_working_since_the_loop_started(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    at = ago(seconds=30)
    written = backend.lifecycle.beat(beat(at))
    assert written.beat is not None
    assert worker(api, idp) == {
        "state": "working",
        **EMPTY,
        "since": stamp(written.beat.started_at),
        "step": "carry",
    }


def test_a_fresh_beat_between_steps_is_working_without_a_step(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=5), step=None))
    body = worker(api, idp)
    assert (body["state"], body["step"]) == ("working", None)


def test_a_beat_older_than_three_minutes_is_silent_since_it_was_seen(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    at = ago(minutes=3, seconds=10)
    backend.lifecycle.beat(beat(at))
    assert worker(api, idp) == {"state": "silent", **EMPTY, "last_seen": stamp(at)}


def test_a_beat_that_stopped_on_request_is_silent_even_when_fresh(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    at = ago(seconds=10)
    backend.lifecycle.beat(beat(at, step=None, stopped=Stopped.REQUEST))
    assert worker(api, idp) == {"state": "silent", **EMPTY, "last_seen": stamp(at)}


def test_a_beat_that_stopped_idle_is_asleep_until_it_is_three_minutes_old_then_silent(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    old = ago(minutes=3, seconds=10)
    backend.lifecycle.beat(beat(old, step=None, stopped=Stopped.IDLE))
    assert worker(api, idp) == {"state": "silent", **EMPTY, "last_seen": stamp(old)}
    at = ago(seconds=10)
    backend.lifecycle.beat(beat(at, step=None, stopped=Stopped.IDLE))
    assert worker(api, idp) == {
        "state": "asleep",
        **EMPTY,
        "since": stamp(at),
        "reason": "idle",
    }


def test_a_live_beat_from_a_loop_that_started_after_the_sleep_is_working(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.beat(beat(ago(seconds=20), started_at=ago(seconds=50)))
    assert worker(api, idp)["state"] == "working"


def test_a_fresh_beat_from_the_loop_that_wrote_the_sleep_is_still_asleep(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept, datetime.now(UTC) + timedelta(hours=2)), slept)
    backend.lifecycle.beat(beat(ago(seconds=20)))
    body = worker(api, idp)
    assert (body["state"], body["reason"], body["since"]) == ("asleep", "idle", stamp(slept))


def test_a_beat_older_than_the_sleep_does_not_make_the_worker_run(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.sleep(sleep(ago(seconds=5)), ago(seconds=5))
    backend.lifecycle.beat(beat(ago(seconds=30)))
    assert worker(api, idp)["state"] == "asleep"


def test_an_accepted_start_is_starting_since_the_request_until_a_beat_after_it(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(hours=2)
    backend.lifecycle.sleep(sleep(slept, ago(minutes=10)), slept)
    backend.lifecycle.beat(beat(ago(hours=2, seconds=-5), step=None, stopped=Stopped.IDLE))
    requested = ago(minutes=3)
    backend.lifecycle.start_requested(requested)
    assert worker(api, idp) == {
        "state": "starting",
        **EMPTY,
        "since": stamp(requested),
        "late": False,
    }
    backend.lifecycle.beat(beat(ago(seconds=10), started_at=ago(minutes=1)))
    assert worker(api, idp)["state"] == "working"


def test_a_start_with_no_beat_is_late_after_twenty_minutes(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(hours=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.start_requested(ago(minutes=19, seconds=50))
    assert worker(api, idp)["late"] is False
    backend.lifecycle.start_requested(ago(minutes=20, seconds=10))
    body = worker(api, idp)
    assert (body["state"], body["late"]) == ("starting", True)


def test_a_worker_that_woke_and_has_not_beaten_yet_is_starting(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(hours=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.start_requested(ago(minutes=4))
    backend.lifecycle.woke(ago(minutes=1))
    assert worker(api, idp)["state"] == "starting"


def test_a_beat_ten_minutes_after_the_sleep_is_the_loops_own_and_an_earlier_one_is_not(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=11)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.beat(beat(ago(seconds=20)))
    assert worker(api, idp)["state"] == "working"
    backend.lifecycle.woke(ago(minutes=10))
    slept = ago(minutes=10, seconds=19)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.beat(beat(ago(seconds=20)))
    assert worker(api, idp)["state"] == "asleep"


def test_a_start_older_than_two_hours_is_ignored(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, backend = served
    slept = ago(hours=5)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.start_requested(ago(hours=2, seconds=-30))
    assert worker(api, idp)["state"] == "starting"
    backend.lifecycle.start_requested(ago(hours=2))
    assert worker(api, idp)["state"] == "asleep"


def test_an_old_start_beside_a_missing_or_damaged_record_reads_none(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.start_requested(ago(hours=3))
    assert worker(api, idp) == {"state": "none", **EMPTY}
    backend.lifecycle.beat(beat(ago(seconds=5)))
    damage_lifecycle(backend.records)
    assert worker(api, idp) == {"state": "none", **EMPTY}


def test_a_start_that_does_not_load_is_no_start(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, backend = served
    slept = ago(hours=1)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.start_requested(ago(minutes=3))
    damage_start(backend.records)
    assert worker(api, idp)["state"] == "asleep"


def test_a_start_dated_with_the_last_beat_or_sleep_is_not_newer_than_it(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    at = ago(minutes=3)
    backend.lifecycle.sleep(sleep(at), at)
    backend.lifecycle.start_requested(at)
    assert worker(api, idp)["state"] == "asleep"
    backend.lifecycle.start_requested(at + timedelta(seconds=1))
    assert worker(api, idp)["state"] == "starting"


def test_a_sleep_after_the_start_ends_it(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, backend = served
    backend.lifecycle.start_requested(ago(hours=2))
    slept = ago(hours=1)
    backend.lifecycle.sleep(sleep(slept), slept)
    assert worker(api, idp)["state"] == "asleep"


def test_a_wake_time_in_the_past_is_still_reported_as_the_wake_time(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept, wake = ago(hours=3), ago(minutes=15)
    backend.lifecycle.sleep(sleep(slept, wake), slept)
    body = worker(api, idp)
    assert (body["state"], body["wake_at"]) == ("asleep", stamp(wake))


def test_a_lifecycle_record_that_cannot_be_read_is_none(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=5)))
    damage_lifecycle(backend.records)
    assert worker(api, idp) == {"state": "none", **EMPTY}


def test_a_sleep_with_a_wake_time_is_asleep_for_idle(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept, wake = ago(minutes=2), datetime.now(UTC) + timedelta(hours=2)
    backend.lifecycle.sleep(sleep(slept, wake), slept)
    assert worker(api, idp) == {
        "state": "asleep",
        **EMPTY,
        "since": stamp(slept),
        "wake_at": stamp(wake),
        "reason": "idle",
    }


def test_a_sleep_with_nothing_parked_and_no_wake_time_is_idle(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    body = worker(api, idp)
    assert (body["state"], body["reason"], body["wake_at"]) == ("asleep", "idle", None)


def test_a_sleep_with_runs_parked_and_no_wake_time_waits_for_the_owner(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept, parked=2), slept)
    assert worker(api, idp)["reason"] == "owner"


def test_a_sleep_while_the_owner_holds_the_store_waits_for_the_owner(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.control.set_store(True, OWNER, ago(minutes=1))
    assert worker(api, idp)["reason"] == "owner"


def test_a_sleep_while_the_month_limit_holds_the_store_is_month(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept, datetime.now(UTC) + timedelta(days=3)), slept)
    backend.control.set_store(True, MONTH_ACTOR, ago(minutes=1))
    body = worker(api, idp)
    assert (body["state"], body["reason"]) == ("asleep", "month")


def test_a_month_hold_from_an_earlier_month_is_not_a_hold(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept, datetime.now(UTC) + timedelta(hours=1)), slept)
    backend.control.set_store(True, MONTH_ACTOR, ago(days=70))
    assert worker(api, idp)["reason"] == "idle"


def test_a_store_control_that_cannot_be_read_counts_as_a_hold(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.control.set_store(True, OWNER, ago(minutes=1))
    damage_store_control(backend.records)
    assert worker(api, idp)["reason"] == "owner"


def test_a_sleep_decides_over_the_beat_written_after_it(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.beat(beat(ago(seconds=20), step=None, stopped=Stopped.IDLE))
    assert worker(api, idp)["state"] == "asleep"


def test_an_alert_is_reported_with_its_kind_and_time_and_nothing_else(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    at = ago(minutes=4)
    backend.lifecycle.beat(beat(ago(minutes=10)))
    backend.lifecycle.alerted(Alert(kind=AlertKind.NO_HEARTBEAT, at=at, key="beat-1"))
    body = worker(api, idp)
    assert body["state"] == "silent"
    assert body["alert"] == {"kind": "no_heartbeat", "at": stamp(at)}
    assert "machine-1" not in str(body)
    assert "b-1" not in str(body)


def test_the_route_needs_the_read_scope_and_a_caller(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, _ = served
    assert call(api, idp, "GET", "/worker", token=access_token(idp, READ_ONLY)).status_code == 200
    assert call(api, idp, "GET", "/worker", token=access_token(idp, WRITE_ONLY)).status_code == 403
    bare = call(api, idp, "GET", "/worker", headers={"Authorization": "Bearer nonsense"})
    assert bare.status_code == 401


RUN_A = "run-aaaa"
RUN_B = "run-bbbb"
RUN_C = "run-cccc"


def listing(at: datetime, *runs: str, waiting: tuple[str, ...] = ()) -> RunningSlots:
    return RunningSlots(
        schema_version="1.0",
        at=at,
        host="machine-1",
        slots=tuple(
            RunningSlot(
                run_id=run, step="carry", started_at=at - timedelta(minutes=5), limit_seconds=900.0
            )
            for run in runs
        ),
        waiting=tuple(
            SlotWait(
                run_id=run,
                reason=f"waiting for a slot: {len(runs)} running, {index or 'none'} ahead",
                since=at - timedelta(minutes=1),
            )
            for index, run in enumerate(waiting)
        ),
    )


def test_a_fresh_list_from_this_boot_shows_each_slot_and_each_wait(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    now = ago(seconds=10)
    backend.lifecycle.beat(beat(now, started_at=ago(hours=1)))
    backend.lifecycle.running_slots(listing(now, RUN_A, RUN_B, waiting=(RUN_C,)))
    body = worker(api, idp)
    assert [(slot["run_id"], slot["step"], slot["limit_seconds"]) for slot in body["slots"]] == [
        (RUN_A, "carry", 900.0),
        (RUN_B, "carry", 900.0),
    ]
    assert body["slots"][0]["started_at"] == stamp(now - timedelta(minutes=5))
    assert [(wait["run_id"], wait["reason"]) for wait in body["waiting"]] == [
        (RUN_C, "waiting for a slot: 2 running, none ahead")
    ]


def test_two_steps_of_one_run_and_a_waiting_task_are_shown_with_their_tasks(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    now = ago(seconds=10)
    backend.lifecycle.beat(beat(now, started_at=ago(hours=1)))
    began = now - timedelta(minutes=5)
    slots = tuple(
        RunningSlot(run_id=RUN_A, task_id=task, step="carry", started_at=began, limit_seconds=900.0)
        for task in (None, "parse", "lint")
    )
    wait = SlotWait(run_id=RUN_A, task_id="docs", reason="waiting for a slot", since=began)
    whole = SlotWait(run_id=RUN_A, reason="waiting for a slot", since=began)
    backend.lifecycle.running_slots(
        RunningSlots(
            schema_version="1.0", at=now, host="machine-1", slots=slots, waiting=(wait, whole)
        )
    )
    body = worker(api, idp)
    assert "task_id" not in body["slots"][0]
    assert "task_id" not in body["waiting"][1]
    assert [slot.get("task_id") for slot in body["slots"]] == [None, "parse", "lint"]
    assert [slot["run_id"] for slot in body["slots"]] == [RUN_A] * 3
    assert [(w["run_id"], w.get("task_id")) for w in body["waiting"]] == [
        (RUN_A, "docs"),
        (RUN_A, None),
    ]


def test_a_working_worker_with_no_list_shows_no_slots(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=10)))
    body = worker(api, idp)
    assert body["state"] == "working"
    assert "slots" not in body
    assert "waiting" not in body


def test_a_list_from_before_this_loop_started_shows_nothing(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=10), started_at=ago(minutes=30)))
    backend.lifecycle.running_slots(listing(ago(hours=1), RUN_A, waiting=(RUN_B,)))
    assert "slots" not in worker(api, idp)


def test_a_list_twenty_minutes_old_shows_nothing(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=10), started_at=ago(hours=2)))
    backend.lifecycle.running_slots(listing(ago(minutes=21), RUN_A))
    assert "slots" not in worker(api, idp)


def test_a_list_older_than_the_sleep_shows_nothing(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    slept = ago(minutes=2)
    backend.lifecycle.running_slots(listing(ago(minutes=5), RUN_A))
    backend.lifecycle.sleep(sleep(slept), slept)
    backend.lifecycle.beat(beat(ago(seconds=10), started_at=ago(seconds=50)))
    body = worker(api, idp)
    assert body["state"] == "working"
    assert "slots" not in body


def test_a_list_that_does_not_load_shows_no_slots_and_no_error(
    served: tuple[str, Backend], idp: FakeIdp
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=10)))
    damage_slots(backend.records)
    body = worker(api, idp)
    assert body["state"] == "working"
    assert "slots" not in body


def test_a_sleeping_worker_shows_no_slots(served: tuple[str, Backend], idp: FakeIdp) -> None:
    api, backend = served
    at = ago(seconds=10)
    backend.lifecycle.beat(beat(at, step=None, stopped=Stopped.IDLE))
    backend.lifecycle.running_slots(listing(at, RUN_A))
    body = worker(api, idp)
    assert body["state"] == "asleep"
    assert "slots" not in body


def test_a_store_that_fails_to_read_the_list_shows_no_slots_and_no_error(
    served: tuple[str, Backend], idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, backend = served
    backend.lifecycle.beat(beat(ago(seconds=10)))

    def away(self: object) -> None:
        raise StoreUnavailableError("the table did not answer")

    monkeypatch.setattr(type(backend.lifecycle), "slots", away)
    body = worker(api, idp)
    assert body["state"] == "working"
    assert "slots" not in body

"""The time of an accepted start, kept for the dashboard: written with a real store, read back by
the rule the API answers with."""

from datetime import timedelta

import pytest

from records_fixture import T0
from relay_domain.lifecycle import HostUpdate, Sleep
from relay_domain.worker_status import WorkerState, worker_status
from relay_store.errors import StoreUnavailableError
from rig_fixture import Rig

LAUNCHED = T0 + timedelta(days=1) - timedelta(hours=2)


def slept(rig: Rig) -> None:
    at = rig.now - timedelta(minutes=30)
    rig.store.lifecycle.sleep(
        Sleep(
            slept_at=at,
            wake_at=None,
            cutover_at=T0 - timedelta(days=1),
            parked=(),
            release="v1.0.0",
            limit_usd="40.00",
            status=0,
            host_update=HostUpdate.OK,
        ),
        at,
    )


def stopped_with_work(rig: Rig) -> None:
    rig.submit()
    slept(rig)
    rig.parameters()
    rig.instance("stopped", LAUNCHED)


def test_an_accepted_start_is_recorded_and_the_worker_reads_as_starting(rig: Rig) -> None:
    stopped_with_work(rig)
    rig.start_accepted()
    rig.tick()
    request = rig.store.lifecycle.requested_start()
    assert request is not None
    assert request.requested_at == rig.now
    found = worker_status(rig.store.lifecycle.read(), None, rig.now, request)
    assert (found.state, found.since, found.late) == (WorkerState.STARTING, rig.now, False)
    later = worker_status(
        rig.store.lifecycle.read(), None, rig.now + timedelta(minutes=21), request
    )
    assert later.late is True


@pytest.mark.parametrize("code", ["IncorrectInstanceState", "UnauthorizedOperation"])
def test_a_start_that_was_not_accepted_is_not_recorded(rig: Rig, code: str) -> None:
    stopped_with_work(rig)
    rig.start_refused(code)
    if code != "IncorrectInstanceState":
        rig.message()
    rig.tick()
    assert rig.store.lifecycle.requested_start() is None


def test_a_record_that_cannot_be_written_loses_neither_the_start_nor_the_alert(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_with_work(rig)
    rig.start_refused("UnauthorizedOperation")
    rig.message()
    rig.tick()
    assert rig.alert() is not None
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()

    def refuse(_: object) -> None:
        raise StoreUnavailableError("the start request was not confirmed")

    monkeypatch.setattr(rig.store.lifecycle, "start_requested", refuse)
    found = rig.tick(rig.now + timedelta(minutes=5))
    assert (found["started"], found["notice"]) == (True, "clear")
    assert rig.alert() is None
    assert rig.store.lifecycle.requested_start() is None

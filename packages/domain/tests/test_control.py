from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.control import NEVER_PAUSED, RunControl, StoreControl, Wanted, pending
from relay_domain.events import Actor, ActorKind
from relay_domain.schema import PUBLISHED, render
from relay_domain.states import RunState, is_terminal

RUN = "0194f5a0-0000-7000-8000-000000000001"
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
T0 = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def run_control(wanted: Wanted | str = Wanted.PAUSED, **changes: Any) -> RunControl:
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": RUN,
        "wanted": wanted,
        "requested_by": OWNER,
        "requested_at": T0,
        "version": 0,
    }
    return RunControl.model_validate(fields | changes)


def store_control(
    spans: tuple[tuple[datetime, datetime | None], ...], paused: bool | None = None
) -> StoreControl:
    return StoreControl(
        schema_version="1.0",
        paused=bool(spans) and spans[-1][1] is None if paused is None else paused,
        changed_by=OWNER,
        changed_at=T0,
        spans=spans,
        version=1,
    )


def test_a_run_control_round_trips_through_json() -> None:
    control = run_control(Wanted.CANCELLED, version=3)
    assert RunControl.model_validate_json(control.model_dump_json()) == control


@pytest.mark.parametrize("wanted", ["stopped", "", "Paused"])
def test_a_run_control_wants_one_of_three_things(wanted: str) -> None:
    with pytest.raises(ValidationError):
        run_control(wanted=wanted)


@pytest.mark.parametrize(
    "changes",
    [
        {"version": -1},
        {"requested_at": datetime(2026, 11, 29, 9, 0)},
        {"requested_at": datetime(2026, 11, 29, 9, 0, tzinfo=timezone(timedelta(hours=2)))},
        {"schema_version": "2.0"},
        {"run_id": "../x"},
        {"extra": 1},
    ],
)
def test_a_run_control_refuses_what_is_not_a_record(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        run_control(**changes)


def test_a_store_never_paused_has_no_spans_and_version_zero() -> None:
    assert (NEVER_PAUSED.paused, NEVER_PAUSED.spans, NEVER_PAUSED.version) == (False, (), 0)


def test_a_store_control_round_trips_through_json() -> None:
    control = store_control(((at(0), at(10)), (at(20), None)))
    again = StoreControl.model_validate_json(control.model_dump_json())
    assert again == control
    assert again.spans == ((at(0), at(10)), (at(20), None))


@pytest.mark.parametrize(
    "spans",
    [
        (),
        ((at(0), at(5)),),
        ((at(0), at(5)), (at(5), at(8))),
        ((at(0), at(0)),),
        ((at(0), at(5)), (at(9), None)),
    ],
)
def test_spans_in_order_without_overlap_are_accepted(
    spans: tuple[tuple[datetime, datetime | None], ...],
) -> None:
    assert store_control(spans).spans == spans


@pytest.mark.parametrize(
    "spans",
    [
        ((at(0), at(10)), (at(5), at(20))),
        ((at(10), at(20)), (at(0), at(5))),
        ((at(0), at(10)), (at(9), None)),
        ((at(5), at(2)),),
        ((at(0), None), (at(5), None)),
        ((at(0), None), (at(5), at(8))),
    ],
)
def test_spans_that_overlap_run_backwards_or_stay_open_are_refused(
    spans: tuple[tuple[datetime, datetime | None], ...],
) -> None:
    with pytest.raises(ValidationError):
        store_control(spans, paused=False)
    with pytest.raises(ValidationError):
        store_control(spans, paused=True)


def test_a_span_is_open_exactly_when_the_store_is_paused() -> None:
    with pytest.raises(ValidationError, match="open exactly"):
        store_control((), paused=True)
    with pytest.raises(ValidationError, match="open exactly"):
        store_control(((at(0), None),), paused=False)
    with pytest.raises(ValidationError, match="open exactly"):
        store_control(((at(0), at(1)),), paused=True)


def test_a_span_that_is_not_utc_is_refused() -> None:
    with pytest.raises(ValidationError):
        store_control(((datetime(2026, 11, 29, 9, 0), None),))


@pytest.mark.parametrize("state", list(RunState))
def test_a_pause_is_pending_while_the_run_is_live_and_not_paused(state: RunState) -> None:
    expected = not is_terminal(state) and state is not RunState.PAUSED
    assert pending(run_control(Wanted.PAUSED), state) is expected


@pytest.mark.parametrize("state", list(RunState))
def test_a_resume_is_pending_only_while_the_run_is_paused(state: RunState) -> None:
    assert pending(run_control(Wanted.RUNNING), state) is (state is RunState.PAUSED)


@pytest.mark.parametrize("state", list(RunState))
def test_a_cancel_is_pending_until_the_run_is_terminal(state: RunState) -> None:
    assert pending(run_control(Wanted.CANCELLED), state) is (not is_terminal(state))


@pytest.mark.parametrize("state", list(RunState))
def test_no_control_means_nothing_is_pending(state: RunState) -> None:
    assert pending(None, state) is False


def test_both_controls_are_published() -> None:
    assert PUBLISHED["run-control"] is RunControl
    assert PUBLISHED["store-control"] is StoreControl
    assert '"spans"' in render(StoreControl)

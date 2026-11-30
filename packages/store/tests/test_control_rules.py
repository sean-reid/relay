from datetime import timedelta

import pytest

from records_fixture import OWNER, T0
from relay_domain.control import NEVER_PAUSED, RunControl, StoreControl, Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState, is_terminal
from relay_store.control_rules import decide_run, decide_store
from relay_store.errors import CancellingError, ControlTimeError, NotLiveError, NotPausedError

RUN = "0194f5a0-0000-7000-8000-000000000001"
LATER = Actor(kind=ActorKind.OWNER, id="phone")

NEW, SAME = "new", "same"
LIVE, PAUSED, ENDED, CANCELLED_RUN = "live", "paused", "ended", "cancelled run"
ERRORS = {
    "not live": NotLiveError,
    "cancelling": CancellingError,
    "not paused": NotPausedError,
}
HELD = [None, Wanted.PAUSED, Wanted.RUNNING, Wanted.CANCELLED]

# wanted, held, kind of run state -> outcome
TABLE = {
    (Wanted.PAUSED, None, LIVE): NEW,
    (Wanted.PAUSED, None, PAUSED): NEW,
    (Wanted.PAUSED, None, ENDED): "not live",
    (Wanted.PAUSED, Wanted.PAUSED, LIVE): SAME,
    (Wanted.PAUSED, Wanted.PAUSED, PAUSED): SAME,
    (Wanted.PAUSED, Wanted.PAUSED, ENDED): "not live",
    (Wanted.PAUSED, Wanted.RUNNING, LIVE): NEW,
    (Wanted.PAUSED, Wanted.RUNNING, PAUSED): NEW,
    (Wanted.PAUSED, Wanted.RUNNING, ENDED): "not live",
    (Wanted.PAUSED, Wanted.CANCELLED, LIVE): "cancelling",
    (Wanted.PAUSED, Wanted.CANCELLED, PAUSED): "cancelling",
    (Wanted.PAUSED, Wanted.CANCELLED, ENDED): "not live",
    (Wanted.RUNNING, None, LIVE): "not paused",
    (Wanted.RUNNING, None, PAUSED): NEW,
    (Wanted.RUNNING, None, ENDED): "not live",
    (Wanted.RUNNING, Wanted.PAUSED, LIVE): NEW,
    (Wanted.RUNNING, Wanted.PAUSED, PAUSED): NEW,
    (Wanted.RUNNING, Wanted.PAUSED, ENDED): "not live",
    (Wanted.RUNNING, Wanted.RUNNING, LIVE): "not paused",
    (Wanted.RUNNING, Wanted.RUNNING, PAUSED): SAME,
    (Wanted.RUNNING, Wanted.RUNNING, ENDED): "not live",
    (Wanted.RUNNING, Wanted.CANCELLED, LIVE): "cancelling",
    (Wanted.RUNNING, Wanted.CANCELLED, PAUSED): "cancelling",
    (Wanted.RUNNING, Wanted.CANCELLED, ENDED): "not live",
    (Wanted.CANCELLED, None, LIVE): NEW,
    (Wanted.CANCELLED, None, PAUSED): NEW,
    (Wanted.CANCELLED, None, ENDED): "not live",
    (Wanted.CANCELLED, Wanted.PAUSED, LIVE): NEW,
    (Wanted.CANCELLED, Wanted.PAUSED, PAUSED): NEW,
    (Wanted.CANCELLED, Wanted.PAUSED, ENDED): "not live",
    (Wanted.CANCELLED, Wanted.RUNNING, LIVE): NEW,
    (Wanted.CANCELLED, Wanted.RUNNING, PAUSED): NEW,
    (Wanted.CANCELLED, Wanted.RUNNING, ENDED): "not live",
    (Wanted.CANCELLED, Wanted.CANCELLED, LIVE): SAME,
    (Wanted.CANCELLED, Wanted.CANCELLED, PAUSED): SAME,
    (Wanted.CANCELLED, Wanted.CANCELLED, ENDED): "not live",
}


TABLE |= {
    (wanted, held, CANCELLED_RUN): (
        SAME if wanted is held is Wanted.CANCELLED else TABLE[(wanted, held, ENDED)]
    )
    for wanted in Wanted
    for held in HELD
}


def kind(state: RunState) -> str:
    if state is RunState.CANCELLED:
        return CANCELLED_RUN
    if is_terminal(state):
        return ENDED
    return PAUSED if state is RunState.PAUSED else LIVE


def held_control(wanted: Wanted | None, version: int = 4) -> RunControl | None:
    if wanted is None:
        return None
    return RunControl(
        schema_version="1.0",
        run_id=RUN,
        wanted=wanted,
        requested_by=OWNER,
        requested_at=T0,
        version=version,
    )


def test_the_table_names_every_case() -> None:
    kinds = {kind(state) for state in RunState}
    assert set(TABLE) == {(w, h, k) for w in Wanted for h in HELD for k in kinds}


@pytest.mark.parametrize("state", list(RunState))
@pytest.mark.parametrize("held", HELD)
@pytest.mark.parametrize("wanted", list(Wanted))
def test_every_state_held_control_and_request_has_the_outcome_in_the_table(
    state: RunState, held: Wanted | None, wanted: Wanted
) -> None:
    outcome = TABLE[(wanted, held, kind(state))]
    stored = held_control(held)
    later = T0 + timedelta(minutes=5)
    if outcome in ERRORS:
        with pytest.raises(ERRORS[outcome]):
            decide_run(RUN, state, stored, wanted, LATER, later)
        return
    decided = decide_run(RUN, state, stored, wanted, LATER, later)
    if outcome == SAME:
        assert decided.changed is False
        assert decided.control is stored
        return
    assert decided.changed is True
    assert decided.control == RunControl(
        schema_version="1.0",
        run_id=RUN,
        wanted=wanted,
        requested_by=LATER,
        requested_at=later,
        version=0 if stored is None else stored.version + 1,
    )


def store(paused: bool, *spans: tuple[int, int | None]) -> StoreControl:
    return StoreControl(
        schema_version="1.0",
        paused=paused,
        changed_by=OWNER,
        changed_at=T0,
        spans=tuple(
            (T0 + timedelta(minutes=a), None if b is None else T0 + timedelta(minutes=b))
            for a, b in spans
        ),
        version=len(spans) * 2 - (1 if paused else 0),
    )


def test_a_first_pause_opens_a_span_on_version_one() -> None:
    decided = decide_store(NEVER_PAUSED, True, LATER, T0)
    assert decided.changed
    assert decided.control.paused
    assert decided.control.spans == ((T0, None),)
    assert (decided.control.version, decided.control.changed_by) == (1, LATER)


def test_a_resume_closes_the_open_span_at_the_time_given() -> None:
    held = store(True, (0, None))
    decided = decide_store(held, False, LATER, T0 + timedelta(minutes=7))
    assert decided.changed
    assert not decided.control.paused
    assert decided.control.spans == ((T0, T0 + timedelta(minutes=7)),)
    assert decided.control.version == held.version + 1


def test_a_second_pause_adds_a_span_after_the_first() -> None:
    held = store(False, (0, 5))
    decided = decide_store(held, True, LATER, T0 + timedelta(minutes=9))
    assert [end for _, end in decided.control.spans] == [T0 + timedelta(minutes=5), None]


@pytest.mark.parametrize("paused", [True, False])
def test_setting_the_state_it_is_in_changes_nothing(paused: bool) -> None:
    held = store(True, (0, None)) if paused else store(False, (0, 5))
    decided = decide_store(held, paused, LATER, T0 + timedelta(hours=1))
    assert decided.changed is False
    assert decided.control is held
    unwritten = decide_store(NEVER_PAUSED, False, LATER, T0)
    assert (unwritten.changed, unwritten.control) == (False, NEVER_PAUSED)


MONTH = Actor(kind=ActorKind.CONTROLLER, id="month-limit")


def test_an_owners_pause_takes_over_a_pause_a_controller_made() -> None:
    held = store(True, (0, None)).model_copy(update={"changed_by": MONTH})
    at = T0 + timedelta(minutes=30)
    decided = decide_store(held, True, LATER, at)
    assert decided.changed
    assert decided.control.spans == held.spans
    assert (decided.control.changed_by, decided.control.changed_at) == (LATER, at)
    assert decided.control.version == held.version + 1
    again = decide_store(decided.control, True, LATER, at + timedelta(minutes=1))
    assert (again.changed, again.control) == (False, decided.control)


def test_a_controller_never_takes_over_an_owners_pause_or_its_own() -> None:
    owned = store(True, (0, None))
    assert not decide_store(owned, True, MONTH, T0 + timedelta(minutes=5)).changed
    held = owned.model_copy(update={"changed_by": MONTH})
    assert not decide_store(held, True, MONTH, T0 + timedelta(minutes=5)).changed


def test_a_resume_dated_before_the_pause_is_refused() -> None:
    with pytest.raises(ControlTimeError):
        decide_store(store(True, (10, None)), False, LATER, T0 + timedelta(minutes=9))
    assert decide_store(store(True, (10, None)), False, LATER, T0 + timedelta(minutes=10)).changed


def test_a_pause_dated_before_the_last_resume_is_refused() -> None:
    with pytest.raises(ControlTimeError):
        decide_store(store(False, (0, 10)), True, LATER, T0 + timedelta(minutes=9))
    assert decide_store(store(False, (0, 10)), True, LATER, T0 + timedelta(minutes=10)).changed

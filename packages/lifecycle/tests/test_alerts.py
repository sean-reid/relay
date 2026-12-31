"""When an alert is raised, kept, and cleared, as a table over what the instance and the store show."""

from datetime import timedelta

import pytest
from decide_fixture import (
    KEY,
    LIMIT,
    NOW,
    SILENT,
    STOPPED,
    alert,
    record,
    run_of,
    sleep,
    stored,
    views,
)

from relay_domain.lifecycle import AlertKind
from relay_lifecycle.decide import REFUSED, Clear, Decision, Instance, Raise, State, decide, run_tag

FAILED = alert(AlertKind.START_FAILED, "start_failed:UnauthorizedOperation")
SILENCE = alert(AlertKind.NO_HEARTBEAT, KEY)
WORK = views(stored())
IDLE = views()


def told(found: Decision, start: bool) -> object:
    """What the owner hears about the alert: `notice` now, or `started` once the start is accepted."""
    return found.started if start else found.notice


@pytest.mark.parametrize("held", [FAILED, SILENCE], ids=["start_failed", "no_heartbeat"])
@pytest.mark.parametrize(
    ("instance", "seen", "start", "expected"),
    [
        (STOPPED, WORK, True, Clear()),
        (STOPPED, IDLE, False, Clear()),
        (run_of(State.PENDING, 5), None, False, Clear()),
        (run_of(State.RUNNING, 5), None, False, Clear()),
        (run_of(State.STOPPING), None, False, None),
    ],
    ids=["started", "stopped with nothing to do", "pending", "running", "stopping"],
)
def test_an_alert_is_cleared_once_the_machine_is_no_longer_in_the_failure(
    held: object, instance: Instance, seen: object, start: bool, expected: object
) -> None:
    found = decide(instance, record(sleep(), alert=held), seen, {}, LIMIT, NOW)  # type: ignore[arg-type]
    assert found.start is start
    assert told(found, start) == expected


@pytest.mark.parametrize("state", [State.TERMINATED, State.SHUTTING_DOWN, State.NONE])
def test_an_ongoing_failure_alerts_once_and_a_later_one_alerts_again(state: State) -> None:
    key = f"start_failed:{state.value}"
    first = decide(run_of(state), record(sleep()), None, {}, LIMIT, NOW)
    assert isinstance(first.notice, Raise)
    assert first.notice.key == key
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, key))
    assert decide(run_of(state), held, None, {}, LIMIT, NOW + timedelta(minutes=5)).notice is None
    gone = decide(STOPPED, held, IDLE, {}, LIMIT, NOW + timedelta(hours=1))
    assert gone.notice == Clear()
    cleared = record(sleep())
    again = decide(run_of(state), cleared, None, {}, LIMIT, NOW + timedelta(days=7))
    assert isinstance(again.notice, Raise)
    assert again.notice.key == key


def test_nothing_is_cleared_when_nothing_is_held() -> None:
    for instance, seen in ((STOPPED, IDLE), (STOPPED, WORK), (run_of(State.PENDING), None)):
        found = decide(instance, record(sleep()), seen, {}, LIMIT, NOW)
        assert found.notice is None
        assert found.started is None


def test_a_running_machine_that_is_silent_keeps_its_alert() -> None:
    held = record(sleep(), alert=SILENCE)
    found = decide(SILENT, held, WORK, {}, LIMIT, NOW)
    assert found.notice is None


RUN = "a" * 64
OTHER = "b" * 64
REFUSAL = alert(AlertKind.START_FAILED, REFUSED + run_tag(RUN))


def test_a_refused_manifest_alerts_once_naming_the_run_and_starts_nothing() -> None:
    found = decide(STOPPED, record(sleep()), IDLE, {}, LIMIT, NOW, refused=(RUN,))
    assert found.start is False
    assert isinstance(found.notice, Raise)
    assert (found.notice.kind, found.notice.key) == (AlertKind.START_FAILED, REFUSED + run_tag(RUN))
    assert RUN in found.notice.text
    assert found.notice.text.startswith(
        f"relay ignores run {RUN}: its saved handoff does not match what was uploaded."
    )
    held = record(sleep(), alert=REFUSAL)
    assert decide(STOPPED, held, IDLE, {}, LIMIT, NOW, refused=(RUN,)).notice is None


def test_a_refused_run_is_not_work_but_other_work_still_starts_the_machine() -> None:
    found = decide(STOPPED, record(sleep()), WORK, {}, LIMIT, NOW, refused=(RUN,))
    assert found.start is True
    assert isinstance(found.started, Raise)
    held = record(sleep(), alert=REFUSAL)
    kept = decide(STOPPED, held, WORK, {}, LIMIT, NOW, refused=(RUN,))
    assert (kept.start, kept.started) == (True, None)


def test_a_refusal_is_cleared_when_the_run_is_gone_and_survives_a_machine_coming_up() -> None:
    held = record(sleep(), alert=REFUSAL)
    assert decide(STOPPED, held, IDLE, {}, LIMIT, NOW).notice == Clear()
    assert decide(run_of(State.PENDING, 5), held, None, {}, LIMIT, NOW).notice is None
    assert decide(run_of(State.RUNNING, 5), held, None, {}, LIMIT, NOW).notice is None


def test_a_second_refused_run_alerts_again_naming_both_and_losing_one_does_not() -> None:
    first = decide(STOPPED, record(sleep()), IDLE, {}, LIMIT, NOW, refused=(RUN,))
    assert isinstance(first.notice, Raise)
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, first.notice.key))
    both = decide(STOPPED, held, IDLE, {}, LIMIT, NOW, refused=(RUN, OTHER))
    assert isinstance(both.notice, Raise)
    assert RUN in both.notice.text
    assert OTHER in both.notice.text
    assert both.notice.key != first.notice.key
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, both.notice.key))
    assert decide(STOPPED, held, IDLE, {}, LIMIT, NOW, refused=(OTHER,)).notice is None
    assert decide(STOPPED, held, IDLE, {}, LIMIT, NOW, refused=(RUN, OTHER)).notice is None


def test_the_alert_says_how_to_repair_the_manifest() -> None:
    found = decide(STOPPED, record(sleep()), IDLE, {}, LIMIT, NOW, refused=(RUN,))
    assert isinstance(found.notice, Raise)
    assert "Uploading the same bundle again rewrites it." in found.notice.text


def test_the_alert_names_a_few_runs_and_counts_the_rest() -> None:
    many = tuple(f"{n}" * 64 for n in range(8))
    found = decide(STOPPED, record(sleep()), IDLE, {}, LIMIT, NOW, refused=many)
    assert isinstance(found.notice, Raise)
    assert "and 3 more" in found.notice.text
    assert len(found.notice.key) <= 96

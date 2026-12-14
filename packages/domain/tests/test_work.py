import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from relay_domain.choice import Asked, RunView
from relay_domain.control import Wanted
from relay_domain.states import RunState
from relay_domain.work import NOT_HELD, Due, Month, Why, month_end, next_work

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CUTOVER = NOW - timedelta(hours=1)
AFTER = CUTOVER + timedelta(minutes=1)
BEFORE = CUTOVER - timedelta(minutes=1)
SOON = NOW + timedelta(minutes=5)
LATER = NOW + timedelta(minutes=20)
PAST = NOW - timedelta(minutes=5)
MONTH_END = datetime(2026, 12, 1, tzinfo=UTC)
HELD = Month(True, MONTH_END)

WORK = Due(True, None, Why.WORK)
OWNER = Due(False, None, Why.OWNER)


def view(state: RunState, **fields: Any) -> RunView:
    return RunView(state, **fields)


CASES: list[tuple[str, list[RunView], Month, Due]] = [
    ("an empty store", [], NOT_HELD, Due(False, None, Why.NONE)),
    ("only a terminal run", [view(RunState.MERGED)], NOT_HELD, Due(False, None, Why.NONE)),
    ("queued", [view(RunState.QUEUED)], NOT_HELD, WORK),
    ("running", [view(RunState.RUNNING)], NOT_HELD, WORK),
    ("verifying", [view(RunState.VERIFYING)], NOT_HELD, WORK),
    (
        "queued with a pause asked",
        [view(RunState.QUEUED, wanted=Wanted.PAUSED, control_pending=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "running with a cancel asked",
        [view(RunState.RUNNING, wanted=Wanted.CANCELLED, control_pending=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "verifying with a cancel asked",
        [view(RunState.VERIFYING, wanted=Wanted.CANCELLED, control_pending=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "paused with a resume asked",
        [view(RunState.PAUSED, wanted=Wanted.RUNNING, control_pending=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "a request whose application keeps failing waits for its backoff",
        [view(RunState.RUNNING, control_pending=True, control_not_before=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.BACKOFF),
    ),
    (
        "a request whose backoff has passed is applied",
        [view(RunState.RUNNING, control_pending=True, control_not_before=PAST)],
        NOT_HELD,
        WORK,
    ),
    ("a question unanswered", [view(RunState.NEEDS_INPUT)], NOT_HELD, OWNER),
    ("a question answered", [view(RunState.NEEDS_INPUT, workable=True)], NOT_HELD, WORK),
    (
        "a question answered, the run backing off",
        [view(RunState.NEEDS_INPUT, workable=True, step_not_before=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.BACKOFF),
    ),
    (
        "a backoff in the future",
        [view(RunState.RUNNING, step_not_before=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.BACKOFF),
    ),
    (
        "a backoff that has passed",
        [view(RunState.RUNNING, step_not_before=PAST)],
        NOT_HELD,
        WORK,
    ),
    (
        "tasks backing off until one can start",
        [view(RunState.RUNNING, idle_until=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.REST),
    ),
    (
        "tasks that have finished backing off",
        [view(RunState.RUNNING, idle_until=PAST)],
        NOT_HELD,
        WORK,
    ),
    (
        "a publish to request after the cutover",
        [view(RunState.PUBLISHING, automatic=True, reached_publishing=AFTER)],
        NOT_HELD,
        WORK,
    ),
    (
        "a publish to request before the cutover",
        [view(RunState.PUBLISHING, automatic=True, reached_publishing=BEFORE)],
        NOT_HELD,
        OWNER,
    ),
    (
        "on_request with no request",
        [view(RunState.PUBLISHING, automatic=False, reached_publishing=AFTER)],
        NOT_HELD,
        OWNER,
    ),
    (
        "on_request with the owner's request",
        [view(RunState.PUBLISHING, asked=Asked.PENDING)],
        NOT_HELD,
        WORK,
    ),
    (
        "a request whose workspace is on another machine",
        [view(RunState.PUBLISHING, asked=Asked.PENDING, held_here=False)],
        NOT_HELD,
        OWNER,
    ),
    (
        "a failed publish with its retry ahead",
        [view(RunState.PUBLISHING, asked=Asked.FAILED, publish_not_before=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.RETRY),
    ),
    (
        "a failed publish with its retry passed",
        [view(RunState.PUBLISHING, asked=Asked.FAILED, publish_not_before=PAST)],
        NOT_HELD,
        WORK,
    ),
    ("paused by the owner", [view(RunState.PAUSED)], NOT_HELD, OWNER),
    ("ready", [view(RunState.READY)], NOT_HELD, OWNER),
    (
        "a damaged control",
        [view(RunState.RUNNING, control_damaged=True)],
        NOT_HELD,
        OWNER,
    ),
    (
        "the store paused by the owner, running",
        [view(RunState.RUNNING, store_paused=True)],
        NOT_HELD,
        OWNER,
    ),
    (
        "the store paused by the owner, publishing",
        [view(RunState.PUBLISHING, asked=Asked.PENDING, store_paused=True)],
        NOT_HELD,
        OWNER,
    ),
    (
        "the store paused by the owner, a cancel asked",
        [view(RunState.RUNNING, control_pending=True, store_paused=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "the month's hold, queued with no deadline known",
        [view(RunState.QUEUED)],
        HELD,
        Due(False, MONTH_END, Why.MONTH),
    ),
    (
        "the month's hold, running",
        [view(RunState.RUNNING)],
        HELD,
        Due(False, MONTH_END, Why.MONTH),
    ),
    (
        "the month's hold, running with its deadline passed",
        [view(RunState.RUNNING, stop_due=True)],
        HELD,
        WORK,
    ),
    (
        "the month's hold, queued with its deadline passed",
        [view(RunState.QUEUED, stop_due=True)],
        HELD,
        WORK,
    ),
    (
        "the month's hold, verifying",
        [view(RunState.VERIFYING)],
        HELD,
        WORK,
    ),
    (
        "the month's hold, publishing with a request",
        [view(RunState.PUBLISHING, asked=Asked.PENDING)],
        HELD,
        WORK,
    ),
    (
        "the month's hold, publishing to request",
        [view(RunState.PUBLISHING, automatic=True, reached_publishing=AFTER)],
        HELD,
        WORK,
    ),
    (
        "the month's hold, a question answered",
        [view(RunState.NEEDS_INPUT, workable=True)],
        HELD,
        Due(False, MONTH_END, Why.MONTH),
    ),
    (
        "the month's hold, a cancel asked",
        [view(RunState.RUNNING, control_pending=True)],
        HELD,
        WORK,
    ),
    (
        "the month's hold with no end waits for the owner",
        [view(RunState.QUEUED)],
        Month(True, None),
        OWNER,
    ),
    (
        "the month's hold has ended",
        [view(RunState.QUEUED)],
        Month(True, PAST),
        WORK,
    ),
    (
        "a hook's hold on a carry",
        [view(RunState.RUNNING, carry_held_until=SOON)],
        NOT_HELD,
        Due(False, SOON, Why.HELD),
    ),
    (
        "a hook's hold on a run owed its stop",
        [view(RunState.RUNNING, carry_held_until=SOON, stop_due=True)],
        NOT_HELD,
        WORK,
    ),
    (
        "a hook's hold that has ended",
        [view(RunState.RUNNING, carry_held_until=PAST)],
        NOT_HELD,
        WORK,
    ),
    (
        "the earliest of several waits",
        [
            view(RunState.RUNNING, step_not_before=LATER),
            view(RunState.PUBLISHING, asked=Asked.FAILED, publish_not_before=SOON),
            view(RunState.NEEDS_INPUT),
            view(RunState.PAUSED),
        ],
        NOT_HELD,
        Due(False, SOON, Why.RETRY),
    ),
    (
        "the month's end against a backoff",
        [view(RunState.QUEUED), view(RunState.RUNNING, idle_until=MONTH_END - timedelta(days=1))],
        HELD,
        Due(False, MONTH_END - timedelta(days=1), Why.REST),
    ),
    (
        "work beats every wait",
        [view(RunState.RUNNING, step_not_before=SOON), view(RunState.VERIFYING)],
        NOT_HELD,
        WORK,
    ),
]


@pytest.mark.parametrize(("name", "runs", "month", "expected"), CASES, ids=[c[0] for c in CASES])
def test_the_work_a_store_has(name: str, runs: list[RunView], month: Month, expected: Due) -> None:
    assert next_work(runs, CUTOVER, NOW, month) == expected


def test_a_run_waiting_for_input_is_work_once_a_question_takes_its_default() -> None:
    waiting = [view(RunState.NEEDS_INPUT, default_at=SOON)]
    assert next_work(waiting, CUTOVER, NOW, NOT_HELD) == Due(False, SOON, Why.REST)
    assert next_work(waiting, CUTOVER, SOON, NOT_HELD) == WORK
    assert next_work(waiting, CUTOVER, LATER, NOT_HELD) == WORK
    assert next_work([view(RunState.NEEDS_INPUT)], CUTOVER, NOW, NOT_HELD) == OWNER


def test_a_view_from_the_store_alone_takes_a_run_as_free_of_loop_facts() -> None:
    run = RunView.from_store(
        RunState.PUBLISHING,
        workable=False,
        asked=Asked.PENDING,
        automatic=False,
        reached_publishing=None,
        publish_not_before=None,
        wanted=None,
        control_pending=False,
        control_damaged=False,
        store_paused=False,
        stop_due=False,
        default_at=None,
    )
    assert run.held_here
    assert run.step_not_before is None
    assert run.idle_until is None
    assert run.control_not_before is None
    assert run.carry_held_until is None
    assert next_work([run], CUTOVER, NOW, NOT_HELD) == WORK


def test_a_view_from_the_store_alone_needs_every_store_fact() -> None:
    with pytest.raises(TypeError):
        RunView.from_store(RunState.PUBLISHING, asked=Asked.PENDING)  # type: ignore[call-arg]


def test_the_month_ends_at_the_first_of_the_next_one() -> None:
    assert month_end(datetime(2026, 11, 30, 23, 59, tzinfo=UTC)) == MONTH_END
    assert month_end(datetime(2026, 12, 31, tzinfo=UTC)) == datetime(2027, 1, 1, tzinfo=UTC)


def test_work_loads_without_anything_above_the_domain() -> None:
    code = (
        "import sys\n"
        "import relay_domain.work\n"
        "banned = ('relay_controller', 'relay_publish', 'relay_worker', 'relay_gateway',\n"
        "          'relay_store', 'boto3', 'docker')\n"
        "found = sorted(m for m in sys.modules if m.split('.')[0] in banned)\n"
        "assert not found, found\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
